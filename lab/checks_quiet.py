import time
from functools import partial

from lab.checking import Check, CheckFailedError, run_checks
from lab.checks_monitoring import metric_query, sample_labels, sample_value
from lab.kube import Lab, node_names

SETTLE_QUIET_SECONDS = 60
SETTLE_MAX_SECONDS = 600
OBSERVE_SECONDS = 900
POLL_SECONDS = 5
MINUTE_SECONDS = 60
# vmalert evaluates every 15s (values/victoria.yaml), so Watchdog has about 4 samples per minute.
EVALUATION_SECONDS = 15
WATCHDOG_MIN_SAMPLES_PER_MINUTE = 3
# An instant query sees data up to 30s ago (VictoriaMetrics -search.latencyOffset), and the ALERTS samples of
# vmalert become visible up to about 55s after their time (measured). Every query therefore ends
# DATA_DELAY_SECONDS in the past, and the end of the observation waits that long. Then the window of the final
# query is complete and starts at the start of the observation, not in the settling phase.
DATA_DELAY_SECONDS = 120
QUERY_LATENCY_OFFSET_SECONDS = 30
QUERY_OFFSET_SECONDS = DATA_DELAY_SECONDS - QUERY_LATENCY_OFFSET_SECONDS
WATCHDOG = "Watchdog"
FIRING_NOT_WATCHDOG = f'ALERTS{{alertstate="firing", alertname!="{WATCHDOG}"}}'
WATCHDOG_FIRING = f'ALERTS{{alertstate="firing", alertname="{WATCHDOG}"}}'


class QuietDurationError(CheckFailedError):
    pass


def window(selector: str, seconds: int, extra_offset_seconds: int) -> str:
    return f"{selector}[{seconds}s] offset {QUERY_OFFSET_SECONDS + extra_offset_seconds}s"


def describe(samples: list[dict[str, str]]) -> str:
    return "; ".join(str(labels) for labels in samples)


def firing_alerts(lab: Lab, seconds: int) -> list[dict[str, str]]:
    samples = metric_query(lab, f"max_over_time({window(FIRING_NOT_WATCHDOG, seconds, 0)})")
    return [sample_labels(sample) for sample in samples]


def watchdog_samples(lab: Lab, seconds: int, extra_offset_seconds: int) -> float:
    expression = f"count_over_time({window(WATCHDOG_FIRING, seconds, extra_offset_seconds)})"
    return sum(sample_value(sample) for sample in metric_query(lab, expression))


def down_targets(lab: Lab, seconds: int) -> list[dict[str, str]]:
    samples = metric_query(lab, f"min_over_time({window('up', seconds, 0)}) == 0")
    return [sample_labels(sample) for sample in samples]


def unsettled(lab: Lab, quiet_seconds: int) -> list[str]:
    reasons: list[str] = []
    fired = firing_alerts(lab, quiet_seconds)
    if fired:
        reasons.append(f"alerts firing: {describe(fired)}")
    # A target that is down at the start of the observation would fail it, so a restarting exporter counts.
    down = down_targets(lab, quiet_seconds)
    if down:
        reasons.append(f"scrape targets down: {describe(down)}")
    watchdog_needed = WATCHDOG_MIN_SAMPLES_PER_MINUTE * quiet_seconds / MINUTE_SECONDS
    if watchdog_samples(lab, quiet_seconds, 0) < watchdog_needed:
        reasons.append(f"{WATCHDOG} has fewer than {watchdog_needed:.0f} samples in {quiet_seconds}s")
    return reasons


def settle(lab: Lab, quiet_seconds: int, max_seconds: int) -> float:
    start = time.monotonic()
    reasons = unsettled(lab, quiet_seconds)
    while reasons:
        if time.monotonic() - start >= max_seconds:
            raise CheckFailedError(f"not settled after {max_seconds}s: {'; '.join(reasons)}")
        time.sleep(POLL_SECONDS)
        reasons = unsettled(lab, quiet_seconds)
    return time.monotonic() - start


def observe(lab: Lab, observe_seconds: int) -> None:
    start = time.monotonic()
    minutes_reported = 0
    # A poll window longer than the poll interval, so nothing between two polls is missed.
    poll_window = 3 * POLL_SECONDS
    while time.monotonic() - start < observe_seconds + DATA_DELAY_SECONDS:
        time.sleep(POLL_SECONDS)
        elapsed = time.monotonic() - start
        # Earlier polls would look at the time before the observation started.
        if elapsed >= DATA_DELAY_SECONDS + poll_window:
            fired = firing_alerts(lab, poll_window)
            if fired:
                raise CheckFailedError(
                    f"an alert was firing {elapsed - DATA_DELAY_SECONDS:.0f}s into the observation: "
                    f"{describe(fired)}"
                )
        if int(elapsed // MINUTE_SECONDS) > minutes_reported and elapsed <= observe_seconds + POLL_SECONDS:
            minutes_reported = int(elapsed // MINUTE_SECONDS)
            print(
                f"observing: {minutes_reported * MINUTE_SECONDS}s of {observe_seconds}s, no alert fired yet",
                flush=True,
            )
    print(f"observation over; waited {DATA_DELAY_SECONDS}s for the last data to arrive", flush=True)


def no_alert_fired(lab: Lab, observe_seconds: int) -> None:
    fired = firing_alerts(lab, observe_seconds)
    if fired:
        raise CheckFailedError(f"alerts other than {WATCHDOG} fired during the window: {describe(fired)}")


def watchdog_every_minute(lab: Lab, observe_seconds: int) -> None:
    missing = [
        minute
        for minute in range(observe_seconds // MINUTE_SECONDS)
        if watchdog_samples(lab, MINUTE_SECONDS, minute * MINUTE_SECONDS) < WATCHDOG_MIN_SAMPLES_PER_MINUTE
    ]
    if missing:
        raise CheckFailedError(
            f"{WATCHDOG} had fewer than {WATCHDOG_MIN_SAMPLES_PER_MINUTE} samples in these minutes "
            f"(counted back from the end of the window, 0 is the last): {missing}; "
            "vmalert or the ALERTS data was missing"
        )


def no_node_cordoned(lab: Lab, observe_seconds: int) -> None:
    samples = metric_query(
        lab, f"max_over_time({window('kube_node_spec_unschedulable', observe_seconds, 0)})"
    )
    seen = {sample_labels(sample)["node"] for sample in samples}
    missing = sorted(set(node_names(lab)) - seen)
    if missing:
        raise CheckFailedError(f"no kube_node_spec_unschedulable data for nodes {missing}")
    cordoned = sorted(sample_labels(sample)["node"] for sample in samples if sample_value(sample) > 0)
    if cordoned:
        raise CheckFailedError(f"nodes that were cordoned during the window: {cordoned}")


def no_node_not_ready(lab: Lab, observe_seconds: int) -> None:
    ready = 'kube_node_status_condition{condition="Ready", status="true"}'
    samples = metric_query(lab, f"min_over_time({window(ready, observe_seconds, 0)})")
    seen = {sample_labels(sample)["node"] for sample in samples}
    missing = sorted(set(node_names(lab)) - seen)
    if missing:
        raise CheckFailedError(f"no Ready condition data for nodes {missing}")
    not_ready = sorted(sample_labels(sample)["node"] for sample in samples if sample_value(sample) < 1)
    if not_ready:
        raise CheckFailedError(f"nodes that were not Ready during the window: {not_ready}")


def no_target_down(lab: Lab, observe_seconds: int) -> None:
    down = down_targets(lab, observe_seconds)
    if down:
        raise CheckFailedError(f"scrape targets that were down during the window: {describe(down)}")


def print_pending(lab: Lab, observe_seconds: int) -> None:
    pending_alerts = window('ALERTS{alertstate="pending"}', observe_seconds, 0)
    expression = f"max by (alertname) (count_over_time({pending_alerts}))"
    pending = {
        sample_labels(sample)["alertname"]: sample_value(sample) for sample in metric_query(lab, expression)
    }
    if not pending:
        print("info: no alert was pending during the window")
    for name, samples in sorted(pending.items(), key=lambda item: -item[1]):
        print(f"info: pending during the window: {name}, longest about {samples * EVALUATION_SECONDS:.0f}s")


def window_checks(observe_seconds: int) -> list[Check]:
    return [
        (
            f"no alert other than {WATCHDOG} fired at any moment of the {observe_seconds}s",
            partial(no_alert_fired, observe_seconds=observe_seconds),
        ),
        (
            f"{WATCHDOG} fired in every minute of the {observe_seconds}s",
            partial(watchdog_every_minute, observe_seconds=observe_seconds),
        ),
        ("no node was cordoned", partial(no_node_cordoned, observe_seconds=observe_seconds)),
        ("every node was Ready", partial(no_node_not_ready, observe_seconds=observe_seconds)),
        ("no scrape target was down", partial(no_target_down, observe_seconds=observe_seconds)),
    ]


def quiet_baseline(lab: Lab, quiet_seconds: int, settle_max_seconds: int, observe_seconds: int) -> bool:
    if observe_seconds % MINUTE_SECONDS != 0:
        raise QuietDurationError(
            f"observe_seconds must be a multiple of {MINUTE_SECONDS}, got {observe_seconds}"
        )
    try:
        settling = settle(lab, quiet_seconds, settle_max_seconds)
    except CheckFailedError as error:
        print(f"FAIL settling: {error}")
        return False
    print(f"ok settled after {settling:.0f}s: no alert fired and no target was down for {quiet_seconds}s")
    try:
        observe(lab, observe_seconds)
    except CheckFailedError as error:
        print(f"FAIL observation: {error}")
        return False
    passed = run_checks(lab, window_checks(observe_seconds))
    print_pending(lab, observe_seconds)
    return passed


def check_quiet_baseline(lab: Lab) -> bool:
    return quiet_baseline(lab, SETTLE_QUIET_SECONDS, SETTLE_MAX_SECONDS, OBSERVE_SECONDS)
