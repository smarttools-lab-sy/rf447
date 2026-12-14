
#!/usr/bin/env python3
"""Import apartment-level RF447 completion outcomes without publishing private order data."""
import datetime
import hashlib
import hmac
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import urllib.parse
from collections import Counter
from pathlib import Path

API = "https://www.aqaralife-service.kr/api/wallpad"
DB = Path("data.json")


def fingerprint(value, secret):
    return hmac.new(
        secret.encode("utf-8"),
        str(value).encode("utf-8"),
        hashlib.sha256
    ).hexdigest()


def safe_apartment_name(value):
    if not isinstance(value, str):
        return None
    name = value.strip()

    if not name or len(name) > 90:
        return None

    if re.search(r"\d{1,4}\s*(?:동|호)(?![가-힣])", name):
        return None

    if re.search(r"(?:로|길)\s*\d|\d{2,4}-\d{2,4}|@", name):
        return None

    return name


def resolve_site_name(address, key):
    """Return a unique, exact-address building name; otherwise require manual review."""
    if not isinstance(address, str) or not key:
        return None
    # Send only the building-level road address, never unit details.
    match = re.fullmatch(r"([가-힣\s]+(?:로|길)\s*\d+(?:-\d+)?)(?:\s*\([^()]*\))?", address.strip())
    if not match:
        return None
    address = match.group(1).strip()

    query = urllib.parse.urlencode({
        "confmKey": key,
        "currentPage": 1,
        "countPerPage": 5,
        "keyword": str(address),
        "resultType": "json"
    })

    try:
        with urllib.request.urlopen(
            "https://business.juso.go.kr/addrlink/addrLinkApi.do?" + query,
            timeout=15
        ) as response:
            data = json.load(response)["results"]

        if str(data["common"]["errorCode"]) != "0":
            return None

        items = data["juso"]
        total = int(data["common"]["totalCount"])
        if total < 1 or total != len(items):
            return None
        expected = re.sub(r"\s+", "", address)
        names = set()
        for item in items:
            returned = re.sub(r"\s+", "", item.get("roadAddrPart1", ""))
            if expected != returned:
                continue
            name = safe_apartment_name(item.get("bdNm"))
            if not name or "," in name or "，" in name:
                return None
            names.add(name)
        return next(iter(names)) if len(names) == 1 else None

    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return None


def main():
    key = os.environ.get("AQARA_WALLPAD_API_KEY", "").strip()

    if not key:
        raise RuntimeError("Missing AQARA_WALLPAD_API_KEY GitHub secret")

    juso_key = os.environ.get("JUSO_API_KEY", "").strip()

    req = urllib.request.Request(
        API,
        headers={
            "Authorization": "Bearer " + key,
            "Accept": "application/json"
        }
    )

    payload = None

    for attempt in range(1, 4):
        try:
            with urllib.request.urlopen(req, timeout=35) as response:
                payload = json.load(response)
            break

        except urllib.error.HTTPError as exc:
            if exc.code not in (408, 429, 500, 502, 503, 504) or attempt == 3:
                raise RuntimeError(
                    f"Backoffice API HTTP {exc.code}; attempt {attempt}/3"
                ) from None

            print(
                f"Temporary API HTTP {exc.code}; retry {attempt}/3",
                flush=True
            )

        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt == 3:
                raise RuntimeError(
                    f"Backoffice API connection failed after {attempt} attempts "
                    f"({type(exc).__name__})"
                ) from None

            print(
                f"Temporary API connection error; retry {attempt}/3",
                flush=True
            )

        time.sleep(5 * attempt)

    if not isinstance(payload, dict):
        raise RuntimeError("Unexpected API response format")

    cases = payload.get("cases")
    scope = payload.get("scope")

    print(
        f"API scope: {scope!r}; total cases: "
        f"{len(cases) if isinstance(cases, list) else 'missing'}",
        flush=True
    )

    if scope != "full":
        raise RuntimeError(
            "API did not return authenticated full scope; no data imported."
        )

    if not isinstance(cases, list):
        raise RuntimeError("API cases missing; no data imported")

    if any(not isinstance(c, dict) for c in cases):
        raise RuntimeError("Unexpected API case structure; no data imported")

    # Schema diagnostics only. Never log private order details or addresses.
    keys = sorted({k for c in cases for k in c.keys()})

    print(
        "API case field names: " + ", ".join(keys),
        flush=True
    )

    source_counts = Counter(
        c.get("source") if c.get("source") in ("COMPLETION", "IMPORT")
        else "OTHER"
        for c in cases
    )

    result_counts = Counter(
        c.get("result") if c.get("result") in ("SUCCESS", "FAIL", "SPECIAL")
        else "OTHER"
        for c in cases
    )

    print(
        "Source categories: " +
        json.dumps(dict(sorted(source_counts.items())), ensure_ascii=False),
        flush=True
    )

    print(
        "Result categories: " +
        json.dumps(dict(sorted(result_counts.items())), ensure_ascii=False),
        flush=True
    )

    relevant = (
        "status", "installationStatus", "completionStatus",
        "wallpad", "wallpadStatus", "wallpadLinkage",
        "wallpadLinked", "wallpadIntegration", "linkage",
        "linkageStatus", "isLinked", "completed", "completion"
    )

    present = {
        k: sum(k in c and c[k] is not None for c in cases)
        for k in relevant
        if any(k in c for c in cases)
    }

    print(
        "Possible completion/linkage fields (presence counts): " +
        json.dumps(present, ensure_ascii=False),
        flush=True
    )

    db = json.loads(DB.read_text(encoding="utf-8"))

    if not isinstance(db, dict):
        raise RuntimeError("Invalid candidate database structure")

    if not isinstance(db.get("records"), list) or not db["records"]:
        raise RuntimeError("Candidate database records missing")

    if not isinstance(db.get("fieldCases"), list):
        raise RuntimeError("Candidate database fieldCases missing")

    existing = db["fieldCases"]

    if any(not isinstance(c, dict) for c in existing):
        raise RuntimeError("Invalid existing field case structure")

    # Preserve existing cases and earlier import identifiers.
    prior = {
        str(c.get("apiCaseId"))
        for c in existing
        if c.get("apiCaseId")
    }

    hashes = {
        str(c.get("sourceCaseHash"))
        for c in existing
        if c.get("sourceCaseHash")
    }

    added = 0
    linked_manual = 0
    eligible = 0
    skipped = 0
    rejected_sources = 0
    missing_id = 0
    missing_site = 0
    duplicate_count = 0
    needs_apartment_review = 0
    latest_case_date = None

    imported_results = {
        "SUCCESS": 0,
        "FAIL": 0,
        "SPECIAL": 0
    }

    eligible_results = {
        "SUCCESS": 0,
        "FAIL": 0,
        "SPECIAL": 0
    }

    for c in cases:
        date_value = c.get("occurredOn")
        valid_date = None

        if isinstance(date_value, str):
            try:
                valid_date = datetime.date.fromisoformat(
                    date_value[:10]
                ).isoformat()
            except ValueError:
                pass

        if valid_date:
            if latest_case_date is None or valid_date > latest_case_date:
                latest_case_date = valid_date

        outcome = c.get("result")
        origin = c.get("source")

        # Preserve the existing source/result eligibility rules.
        if not (
            (origin == "COMPLETION" and outcome == "SUCCESS")
            or (
                origin in ("COMPLETION", "IMPORT")
                and outcome in ("FAIL", "SPECIAL")
            )
        ):
            rejected_sources += 1
            continue

        eligible += 1
        eligible_results[outcome] += 1

        case_id = c.get("id")
        order_id = c.get("installationOrderId")
        raw_id = order_id or case_id

        if isinstance(raw_id, bool) or not isinstance(raw_id, (str, int)):
            raw_id = None

        if isinstance(raw_id, str) and not raw_id.strip():
            raw_id = None

        apt = safe_apartment_name(c.get("siteName"))

        if not apt:
            apt = resolve_site_name(
                c.get("siteAddress") or c.get("siteName"),
                juso_key
            )
        # Exact building-level address alias, confirmed by operator.
        if not apt and any(
            isinstance(v, str) and re.sub(r"\s+", "", v) in (
                "서울동대문구장한로107", "서울특별시동대문구장한로107"
            ) for v in (c.get("siteAddress"), c.get("siteName"))
        ):
            apt = "장안동 아르떼하임"

        # Invalid cases are excluded individually.
        # Never publish raw identifiers or customer addresses.
        if not raw_id or not apt:
            skipped += 1
            missing_id += int(not raw_id)
            missing_site += int(not apt)

            if raw_id and not apt:
                needs_apartment_review += 1

            continue

        case_hash = fingerprint(
            raw_id if outcome == "SUCCESS"
            else str(raw_id) + ":" + outcome,
            key
        )

        if (
            case_hash in hashes
            or (
                outcome == "SUCCESS"
                and case_id is not None
                and str(case_id) in prior
            )
        ):
            duplicate_count += 1
            continue

        assessment = {
            "SUCCESS": "site_report",
            "FAIL": "site_failure",
            "SPECIAL": "site_special_review"
        }[outcome]

        source_label = (
            "아카라라이프 설치 완료 기록"
            if origin == "COMPLETION"
            else "아카라라이프 기존 수집 자료"
        )

        evidence = {
            "SUCCESS": "아카라라이프 설치 완료 기록의 월패드 연동 성공 사례.",
            "FAIL": source_label + "의 해당 현장 연동 실패 이력.",
            "SPECIAL": source_label + "의 특수 사례. 성공 여부 및 시공 조건 확인 필요."
        }[outcome]

        # Reconcile only a uniquely matching, explicitly manual Backoffice case.
        manual = [x for x in existing if not x.get("sourceCaseHash")
                  and x.get("sourceType") == "아카라라이프 설치 완료 기록 (수동 확인)"
                  and origin == "COMPLETION" and valid_date
                  and x.get("publishedOn") == valid_date
                  and x.get("apartment") == apt
                  and x.get("wallpadModel") and x.get("wallpadModel") == c.get("model")
                  and x.get("wallpadBrand") == c.get("brand")
                  and x.get("assessment") == assessment]
        if len(manual) == 1:
            manual[0]["sourceCaseHash"] = case_hash
            hashes.add(case_hash)
            linked_manual += 1
            duplicate_count += 1
            continue

        record = {
            "apartment": apt,
            "doorlock": "아카라 도어락 (모델 미확인)",
            "wallpadBrand": c.get("brand") or None,
            "wallpadModel": c.get("model") or None,
            "assessment": assessment,
            "evidence": evidence,
            "sourceType": source_label,
            "sourceCaseHash": case_hash,
            "publishedOn": valid_date
        }

        existing.append(record)
        hashes.add(case_hash)

        added += 1
        imported_results[outcome] += 1

    print(
        "Eligible outcomes by result: " +
        json.dumps(eligible_results),
        flush=True
    )

    print(
        f"Eligible completion outcomes: {eligible}; "
        f"newly imported: {added}; "
        f"by result: {imported_results}; "
        f"skipped missing/unsafe site or ID: {skipped}; "
        f"cases requiring apartment-name review: {needs_apartment_review}",
        flush=True
    )

    print(
        f"Import diagnostics (counts only): "
        f"excluded by source/result={rejected_sources}; "
        f"duplicates={duplicate_count}; "
        f"missing ID={missing_id}; "
        f"missing/safety-rejected apartment={missing_site}; "
        f"latest API occurredOn={latest_case_date or 'unknown'}",
        flush=True
    )

    # Verify accounting before writing the candidate database.
    if eligible != added + duplicate_count + skipped:
        raise RuntimeError(
            "Import accounting mismatch; no data imported"
        )

    if eligible == 0:
        raise RuntimeError(
            "No eligible outcomes returned; review API coverage"
        )

    if skipped == eligible:
        raise RuntimeError(
            "All eligible outcomes require review; no data imported"
        )

    if skipped:
        print(
            "WARNING: Eligible Backoffice outcomes skipped due to "
            "missing identity/site information; manual review required.",
            flush=True
        )

    if latest_case_date:
        age = (
            datetime.date.today()
            - datetime.date.fromisoformat(latest_case_date)
        ).days

        if age > 2:
            print(
                f"WARNING: Latest API occurredOn is {age} days old; "
                "verify API coverage against Backoffice.",
                flush=True
            )

    # Write only when valid new cases exist.
    # Existing cases are never deleted or overwritten.
    if added or linked_manual:
        db["updated"] = datetime.date.today().isoformat()

        temporary = DB.with_suffix(".json.tmp")

        temporary.write_text(
            json.dumps(db, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8"
        )

        temporary.replace(DB)

    print(f"Manual cases linked: {linked_manual}", flush=True)
    print(
        "RF447 import completed with review required."
        if skipped
        else "RF447 import completed successfully.",
        flush=True
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Do not expose private API response values or credentials.
        print(
            f"Sync stopped safely: {type(exc).__name__}",
            file=sys.stderr
        )
        sys.exit(1)
