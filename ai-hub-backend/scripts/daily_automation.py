"""Run the daily workflows, checking business results rather than HTTP 200.

Standard library only: GitHub runners need no backend dependencies or database.
Never retry a newsletter POST: a lost response may still have sent messages.
The backend's per-language send ledger handles later scheduled invocations.
Read-only GETs do retry transient failures (timeouts, connection errors, 5xx):
on 2026-11-20 a traffic burst exhausted the API's database pool for ~17 minutes.
Scheduled collections then catch up never-started earlier days: on 2026-12-04 a
GitHub schedule delay pushed a run past Berlin midnight and 2026-12-02 was
never collected.
"""

import argparse
import json
import os
import re
import time
from datetime import date, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


GET_TIMEOUT_SECONDS = 60
NEWSLETTER_TIMEOUT_SECONDS = 300
# Waits between GET attempts: 5 attempts spread over ~7.5 minutes of backoff.
GET_RETRY_DELAYS = (30, 60, 120, 240)
# daily-collect.yml allows 140 minutes. Catch-up never starts a day with less
# than 10 minutes left of this budget, and splits what is left over 2 attempts.
CATCH_UP_BUDGET_SECONDS = 130 * 60
CATCH_UP_MIN_SECONDS = 10 * 60


def catch_up_periods(period, days):
    """The `days` daily periods before `period`, oldest first, then `period`.

    Weekly periods (YYYY-kwNN) have no daily predecessors to catch up.
    """
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", period):
        return [period]
    target = date.fromisoformat(period)
    return [(target - timedelta(days=offset)).isoformat() for offset in range(days, 0, -1)] + [period]


class AutomationError(RuntimeError):
    pass


class CatchUpError(AutomationError):
    """The target period is published; an earlier missed day is not."""


class TransientError(AutomationError):
    """A failure a later identical GET may not repeat."""


class DailyAutomation:
    def __init__(self, base_url, api_key, *, poll_seconds=60, timeout_seconds=3600,
                 retry_delays=GET_RETRY_DELAYS, sleep=time.sleep, clock=time.monotonic):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.poll_seconds = poll_seconds
        self.timeout_seconds = timeout_seconds
        self.retry_delays = tuple(retry_delays)
        self.sleep = sleep
        self.clock = clock

    def request(self, method, path, **params):
        if method != "GET":
            return self._request_once(method, path, params)
        for attempt, delay in enumerate(self.retry_delays + (None,), start=1):
            try:
                return self._request_once(method, path, params)
            except TransientError as exc:
                if delay is None:
                    raise AutomationError(f"{exc} (after {attempt} attempts)") from exc
                print(f"{exc}; retrying in {delay}s (attempt {attempt + 1})", flush=True)
                self.sleep(delay)

    def _request_once(self, method, path, params):
        url = f"{self.base_url}/{path}?{urlencode(params)}"
        headers = {"X-API-Key": self.api_key} if path.startswith("admin/") else {}
        request = Request(url, method=method, headers=headers)
        timeout = NEWSLETTER_TIMEOUT_SECONDS if path == "admin/newsletter" else GET_TIMEOUT_SECONDS
        try:
            with urlopen(request, timeout=timeout) as response:
                result = json.load(response)
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:2000]
            error = TransientError if exc.code >= 500 else AutomationError
            raise error(f"{method} {path}: HTTP {exc.code}: {detail}") from exc
        except (URLError, TimeoutError) as exc:
            raise TransientError(f"{method} {path}: {exc}") from exc
        except ValueError as exc:
            raise AutomationError(f"{method} {path}: {exc}") from exc
        if not isinstance(result, dict):
            raise AutomationError(f"{method} {path}: expected a JSON object")
        return result

    def status(self, period):
        result = self.request("GET", "admin/collect/status", period_id=period)
        if result.get("status") not in {"unknown", "running", "completed", "failed", "empty"}:
            raise AutomationError(f"Invalid collection status: {result}")
        return result

    def content_counts(self, period):
        counts = {}
        for section in ("tech", "tips", "investment"):
            result = self.request("GET", f"{section}/{period}")
            groups = (result,) if section != "investment" else tuple(
                result.get(name) for name in ("primaryMarket", "secondaryMarket", "ma")
            )
            if any(not isinstance(group, dict) or not isinstance(group.get("en"), list) for group in groups):
                raise AutomationError(f"Invalid content response for {section}/{period}")
            counts[section] = sum(len(group["en"]) for group in groups)
        print(f"Published English items for {period}: {json.dumps(counts)}", flush=True)
        if sum(counts.values()) == 0:
            raise AutomationError(f"No published content for {period}; publication is not successful")
        return counts

    def wait_for_collection(self, period):
        deadline = time.monotonic() + self.timeout_seconds
        while True:
            result = self.status(period)
            # Preserve raw counts and the underlying error in Actions logs.
            print(json.dumps(result, ensure_ascii=False), flush=True)
            if result["status"] in {"completed", "failed", "empty"}:
                return result
            if time.monotonic() >= deadline:
                raise AutomationError(
                    f"Collection for {period} has not completed after {self.timeout_seconds}s; "
                    "not starting a concurrent retry"
                )
            time.sleep(self.poll_seconds)

    def collect(self, period):
        result = self.status(period)
        if result["status"] == "completed":
            counts = self.content_counts(period)
            return f"Already collected {period}; verified {sum(counts.values())} published items. No new collection."

        for attempt in range(2):
            if result["status"] != "running":
                # failed/empty are retryable, never evidence of publication.
                print(f"Starting collection {period}, attempt {attempt + 1}", flush=True)
                triggered = self.request("POST", "admin/collect", week_id=period)
                if triggered.get("status") != "started":
                    raise AutomationError(f"Unexpected collection trigger response: {triggered}")
            result = self.wait_for_collection(period)
            if result["status"] == "completed":
                counts = self.content_counts(period)
                return f"Collected {period}; verified {sum(counts.values())} published items."

        raise AutomationError(f"Collection did not publish {period} after two attempts: {json.dumps(result)}")

    def collect_with_catch_up(self, period, days, *, budget_seconds=CATCH_UP_BUDGET_SECONDS):
        """Collect `period` first, then never-started days before it.

        Only `unknown` days are caught up: a delayed schedule leaves exactly
        that. A failed, empty or running earlier day is reported, not
        re-triggered, so one bad day cannot turn every run red. Catch-up uses
        only the time left in `budget_seconds`; the target never waits for it.
        A catch-up failure raises CatchUpError after the target is published.
        """
        started = self.clock()
        lines = [self.collect(period)]
        failures = []
        for earlier in catch_up_periods(period, days)[:-1]:
            remaining = budget_seconds - (self.clock() - started)
            if remaining < CATCH_UP_MIN_SECONDS:
                failures.append(f"{earlier}: not checked, job time budget used up")
                continue
            try:
                state = self.status(earlier)["status"]
                if state == "completed":
                    continue
                if state != "unknown":
                    lines.append(f"Not catching up {earlier}: status is {state}; re-run it by hand.")
                    continue
                saved, self.timeout_seconds = self.timeout_seconds, min(self.timeout_seconds, remaining / 2)
                try:
                    lines.append(self.collect(earlier).replace("Collected", "Caught up", 1))
                finally:
                    self.timeout_seconds = saved
            except AutomationError as exc:
                failures.append(f"{earlier}: {exc}")
        if failures:
            raise CatchUpError(" ".join(lines) + " Catch-up failed for " + "; ".join(failures))
        return " ".join(lines)

    def newsletter(self, period):
        result = self.status(period)
        if result["status"] != "completed":
            raise AutomationError(f"Newsletter blocked: collection is not completed: {json.dumps(result)}")
        self.content_counts(period)
        result = self.request("POST", "admin/newsletter", period_id=period, wait="true")
        print(json.dumps(result, ensure_ascii=False), flush=True)
        if result.get("period_id") != period:
            raise AutomationError("Newsletter response does not match the requested period")
        sent = result.get("total_sent")
        failed = result.get("total_failed")
        skipped = result.get("skipped_already_sent")
        if any(type(value) is not int or value < 0 for value in (sent, failed, skipped)):
            raise AutomationError("Newsletter response has invalid or missing send counts")
        if failed or result.get("held_languages"):
            raise AutomationError(f"Newsletter incomplete for {period}: {json.dumps(result)}")
        if result.get("status") == "sent" and sent > 0:
            return f"Newsletter {period}: sending service accepted {sent} messages; {failed} failed."
        if result.get("status") == "skipped" and sent == 0 and skipped > 0:
            return f"Newsletter {period}: {skipped} language cohorts already sent. No new messages."
        raise AutomationError(f"Newsletter did not send {period}: {json.dumps(result)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("collect", "newsletter"))
    parser.add_argument("--period", required=True)
    parser.add_argument("--catch-up-days", type=int, default=0, choices=range(0, 7),
                        help="collect: also collect unfinished days this many days before --period")
    args = parser.parse_args()
    if not re.fullmatch(r"\d{4}-(?:\d{2}-\d{2}|kw\d{2})", args.period):
        parser.error("period must be YYYY-MM-DD or YYYY-kwNN")
    base_url = os.environ.get("API_BASE_URL", "")
    api_key = os.environ.get("ADMIN_API_KEY", "")
    if not base_url or not api_key:
        parser.error("API_BASE_URL and ADMIN_API_KEY are required")
    automation = DailyAutomation(base_url, api_key)
    failed = target_published = False
    try:
        if args.operation == "collect" and args.catch_up_days:
            summary = automation.collect_with_catch_up(args.period, args.catch_up_days)
        else:
            summary = getattr(automation, args.operation)(args.period)
        target_published = True
    except AutomationError as exc:
        failed = True
        target_published = isinstance(exc, CatchUpError)
        summary = str(exc)
    summary = summary.replace(api_key, "[redacted]")
    summary = re.sub(r"sk-or-v1-[A-Za-z0-9]+", "[redacted]", summary)
    print(("ERROR: " if failed else "") + summary, flush=True)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as stream:
            stream.write(f"### {args.operation}: {'FAILED' if failed else 'verified'}\n\n{summary}\n")
    # RESULT reflects the target period: IndexNow still pings it when only
    # an earlier catch-up day failed.
    if target_published and args.operation == "collect" and os.environ.get("GITHUB_OUTPUT"):
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as stream:
            stream.write("RESULT=completed\n")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
