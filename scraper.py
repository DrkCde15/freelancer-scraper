#!/usr/bin/env python3
"""Freela scraper: find Python freelance/contract programming jobs.

The project intentionally uses only Python's standard library so it can run on
fresh machines without installing dependencies.
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import datetime as dt
from email.message import EmailMessage
import email.utils
import hashlib
import html
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import smtplib
import sqlite3
import ssl
import sys
import time
from typing import Any, Callable, Iterable, Optional
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET


APP_NAME = "freela-scraper"
USER_AGENT = (
    "freela-scraper/1.0 "
    "(personal job-search bot; uses public job pages/APIs/RSS with attribution)"
)

DEFAULT_KEYWORDS = [
    "python",
    "django",
    "flask",
    "fastapi",
    "pandas",
    "selenium",
    "beautifulsoup",
    "scraping",
    "web scraping",
    "automation",
    "api",
    "etl",
    "backend",
    "back-end",
]

FREELANCE_TERMS = [
    "freelance",
    "freelancer",
    "contract",
    "contractor",
    "temporary",
    "part-time",
    "part time",
    "project-based",
    "project based",
    "consultant",
    "consulting",
    "consultoria",
    "autonomo",
    "prestador",
]

FULL_TIME_TERMS = ["full_time", "full time", "full-time", "permanent"]

SENIOR_LEVEL_TERMS = [
    "senior",
    "sr",
    "sr.",
    "lead",
    "tech lead",
    "staff",
    "principal",
    "architect",
    "expert",
    "head",
    "director",
    "manager",
]

ENTRY_LEVEL_TERMS = [
    "entry",
    "entry level",
    "entry-level",
    "trainee",
    "intern",
    "internship",
    "apprentice",
]

JUNIOR_LEVEL_TERMS = [
    "junior",
    "jr",
    "jr.",
    "associate",
]

MID_LEVEL_TERMS = [
    "mid",
    "mid level",
    "mid-level",
    "middle",
    "intermediate",
    "pleno",
]

LOWER_LEVEL_TERMS = ENTRY_LEVEL_TERMS + JUNIOR_LEVEL_TERMS + MID_LEVEL_TERMS

DEFAULT_DATA_DIR = Path("data")
DEFAULT_DB_PATH = DEFAULT_DATA_DIR / "jobs.sqlite"
DEFAULT_JSON_PATH = DEFAULT_DATA_DIR / "latest_jobs.json"
DEFAULT_CSV_PATH = DEFAULT_DATA_DIR / "latest_jobs.csv"
DEFAULT_ENV_PATH = DEFAULT_DATA_DIR / ".env"


class ScraperError(RuntimeError):
    """Raised when a source cannot be fetched or parsed."""


class _HTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._chunks: list[str] = []

    def handle_data(self, data: str) -> None:
        self._chunks.append(data)

    def text(self) -> str:
        return " ".join(self._chunks)


class _WorkanaInitialResultsParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.results_initials = ""

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, Optional[str]]],
    ) -> None:
        if tag != "search" or self.results_initials:
            return
        attr_map = {name: value or "" for name, value in attrs}
        self.results_initials = attr_map.get(":results-initials", "")


def strip_html(value: str) -> str:
    if not value:
        return ""
    parser = _HTMLTextExtractor()
    try:
        parser.feed(value)
        text = parser.text()
    except Exception:
        text = re.sub(r"<[^>]+>", " ", value)
    return normalize_space(html.unescape(text))


def normalize_space(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def fold_accents(value: str) -> str:
    return (
        unicodedata.normalize("NFKD", value or "")
        .encode("ascii", "ignore")
        .decode("ascii")
    )


def load_env_file(path: Path = DEFAULT_ENV_PATH) -> None:
    """Load KEY=VALUE lines without overriding real environment variables."""
    if not path.exists():
        return

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def normalize_url(value: str) -> str:
    if not value:
        return ""
    parsed = urllib.parse.urlsplit(value.strip())
    query_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    kept_pairs = [
        (key, val)
        for key, val in query_pairs
        if not key.lower().startswith("utm_")
        and key.lower() not in {"ref", "ref_src", "source"}
    ]
    normalized_query = urllib.parse.urlencode(kept_pairs, doseq=True)
    return urllib.parse.urlunsplit(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            parsed.path.rstrip("/"),
            normalized_query,
            "",
        )
    )


def parse_iso_datetime(value: Any) -> Optional[str]:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        timestamp = float(value)
        if timestamp > 10_000_000_000:
            timestamp = timestamp / 1000
        return dt.datetime.fromtimestamp(timestamp, tz=dt.timezone.utc).isoformat()

    text = str(value).strip()
    if not text:
        return None

    try:
        parsed = email.utils.parsedate_to_datetime(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc).isoformat()
    except (TypeError, ValueError):
        pass

    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc).isoformat()
    except ValueError:
        return None


def parse_terms(raw: str | Iterable[str]) -> list[str]:
    if isinstance(raw, str):
        pieces = re.split(r"[,;\n]+", raw)
    else:
        pieces = list(raw)
    terms: list[str] = []
    for piece in pieces:
        term = normalize_space(str(piece)).lower()
        if term and term not in terms:
            terms.append(term)
    return terms


def term_in_text(term: str, text: str) -> bool:
    pattern = re.escape(term.lower()).replace(r"\ ", r"\s+")
    return bool(re.search(rf"(?<![a-z0-9]){pattern}(?![a-z0-9])", text.lower()))


def role_level_text(job: "Job") -> str:
    return " ".join([job.title, job.job_type, " ".join(job.tags)]).lower()


def matched_senior_terms(job: "Job") -> list[str]:
    text = role_level_text(job)
    return [term for term in SENIOR_LEVEL_TERMS if term_in_text(term, text)]


def matched_lower_level_terms(job: "Job") -> list[str]:
    text = role_level_text(job)
    return [term for term in LOWER_LEVEL_TERMS if term_in_text(term, text)]


def is_senior_role(job: "Job") -> bool:
    return bool(matched_senior_terms(job))


def infer_job_level(job: "Job") -> str:
    matched = matched_lower_level_terms(job)
    if matched:
        if any(term in matched for term in ENTRY_LEVEL_TERMS):
            return "entry"
        if any(term in matched for term in JUNIOR_LEVEL_TERMS):
            return "junior"
        if any(term in matched for term in MID_LEVEL_TERMS):
            return "mid"
    if is_senior_role(job):
        return "senior+"
    return "not-senior"


def matches_level_filter(job: "Job", level: str) -> bool:
    normalized = (level or "below-senior").lower()
    if normalized == "any":
        return True
    if is_senior_role(job):
        return False
    if normalized == "below-senior":
        return True

    level_terms = {
        "entry": ENTRY_LEVEL_TERMS,
        "junior": ENTRY_LEVEL_TERMS + JUNIOR_LEVEL_TERMS,
        "mid": MID_LEVEL_TERMS,
    }[normalized]
    text = role_level_text(job)
    return any(term_in_text(term, text) for term in level_terms)


def compact_description(value: str, max_len: int = 240) -> str:
    text = normalize_space(strip_html(value))
    if len(text) <= max_len:
        return text
    return text[: max_len - 1].rstrip() + "..."


def http_get_json(
    url: str,
    params: Optional[dict[str, Any]] = None,
    timeout: int = 25,
) -> Any:
    body = http_get_bytes(url, params=params, timeout=timeout)
    return json.loads(body.decode("utf-8", errors="replace"))


def http_get_bytes(
    url: str,
    params: Optional[dict[str, Any]] = None,
    timeout: int = 25,
) -> bytes:
    full_url = build_url(url, params)
    request = urllib.request.Request(
        full_url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json, application/xml, text/xml, */*",
        },
    )

    last_error: Optional[Exception] = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code == 429:
                time.sleep(2 + attempt * 3)
                continue
            raise ScraperError(f"{full_url} returned HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            last_error = exc
            time.sleep(1 + attempt)
    raise ScraperError(f"Could not fetch {full_url}: {last_error}") from last_error


def build_url(url: str, params: Optional[dict[str, Any]]) -> str:
    if not params:
        return url
    clean_params = {
        key: str(value).lower() if isinstance(value, bool) else value
        for key, value in params.items()
        if value is not None and value != ""
    }
    query = urllib.parse.urlencode(clean_params, doseq=True)
    separator = "&" if urllib.parse.urlsplit(url).query else "?"
    return f"{url}{separator}{query}"


@dataclasses.dataclass
class Job:
    source: str
    source_id: str
    title: str
    company: str
    url: str
    apply_url: str = ""
    location: str = ""
    job_type: str = ""
    salary: str = ""
    published_at: Optional[str] = None
    description: str = ""
    tags: list[str] = dataclasses.field(default_factory=list)
    score: int = 0
    matched_terms: list[str] = dataclasses.field(default_factory=list)
    freelance_like: bool = False

    @property
    def fingerprint(self) -> str:
        stable = normalize_url(self.url or self.apply_url)
        if not stable:
            stable = f"{self.source}:{self.source_id}:{self.title}:{self.company}"
        return hashlib.sha1(stable.encode("utf-8")).hexdigest()

    @property
    def search_text(self) -> str:
        return " ".join(
            [
                self.title,
                self.company,
                self.location,
                self.job_type,
                self.salary,
                self.description,
                " ".join(self.tags),
            ]
        ).lower()

    def to_dict(self) -> dict[str, Any]:
        return {
            "fingerprint": self.fingerprint,
            "source": self.source,
            "source_id": self.source_id,
            "title": self.title,
            "company": self.company,
            "url": self.url,
            "apply_url": self.apply_url,
            "location": self.location,
            "job_type": self.job_type,
            "salary": self.salary,
            "published_at": self.published_at,
            "description": compact_description(self.description),
            "tags": ", ".join(self.tags),
            "level": infer_job_level(self),
            "score": self.score,
            "matched_terms": ", ".join(self.matched_terms),
            "freelance_like": self.freelance_like,
        }


@dataclasses.dataclass
class SearchConfig:
    keywords: list[str]
    per_source_limit: int = 40
    strict_freelance: bool = False
    country: Optional[str] = None
    sources: Optional[list[str]] = None
    level: str = "below-senior"


def source_remotive(config: SearchConfig) -> list[Job]:
    query = "python" if "python" in config.keywords else config.keywords[0]
    data = http_get_json(
        "https://remotive.com/api/remote-jobs",
        params={
            "search": query,
            "category": "software-dev",
            "limit": max(config.per_source_limit, 20),
        },
    )
    jobs: list[Job] = []
    for item in data.get("jobs", []):
        jobs.append(
            Job(
                source="Remotive",
                source_id=str(item.get("id") or ""),
                title=normalize_space(item.get("title") or ""),
                company=normalize_space(item.get("company_name") or ""),
                url=item.get("url") or "",
                apply_url=item.get("url") or "",
                location=normalize_space(item.get("candidate_required_location") or ""),
                job_type=normalize_space(item.get("job_type") or ""),
                salary=normalize_space(item.get("salary") or ""),
                published_at=parse_iso_datetime(item.get("publication_date")),
                description=strip_html(item.get("description") or ""),
                tags=[normalize_space(item.get("category") or "")],
            )
        )
    return jobs


def source_remoteok(config: SearchConfig) -> list[Job]:
    data = http_get_json("https://remoteok.com/api")
    if not isinstance(data, list):
        raise ScraperError("Remote OK returned an unexpected response")

    jobs: list[Job] = []
    for item in data[: max(config.per_source_limit * 6, 100)]:
        if not isinstance(item, dict):
            continue
        title = normalize_space(item.get("position") or item.get("title") or "")
        if not title:
            continue

        salary = ""
        min_salary = item.get("salary_min")
        max_salary = item.get("salary_max")
        if min_salary or max_salary:
            salary = f"USD {min_salary or '?'}-{max_salary or '?'}"

        tags = [normalize_space(str(tag)) for tag in item.get("tags") or [] if tag]
        jobs.append(
            Job(
                source="Remote OK",
                source_id=str(item.get("id") or item.get("slug") or ""),
                title=title,
                company=normalize_space(item.get("company") or ""),
                url=item.get("url") or item.get("apply_url") or "",
                apply_url=item.get("apply_url") or item.get("url") or "",
                location=normalize_space(item.get("location") or ""),
                job_type=normalize_space(item.get("type") or ""),
                salary=salary,
                published_at=parse_iso_datetime(item.get("date") or item.get("epoch")),
                description=strip_html(item.get("description") or ""),
                tags=tags,
            )
        )
    return jobs


def source_weworkremotely(config: SearchConfig) -> list[Job]:
    body = http_get_bytes(
        "https://weworkremotely.com/categories/remote-programming-jobs.rss"
    )
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        raise ScraperError("We Work Remotely returned invalid RSS") from exc

    jobs: list[Job] = []
    for item in root.findall(".//item")[: max(config.per_source_limit * 3, 60)]:
        raw_title = text_from_xml(item, "title")
        company, title = split_company_title(raw_title)
        description = strip_html(text_from_xml(item, "description"))
        categories = [normalize_space(cat.text or "") for cat in item.findall("category")]
        jobs.append(
            Job(
                source="We Work Remotely",
                source_id=text_from_xml(item, "guid") or text_from_xml(item, "link"),
                title=title,
                company=company,
                url=text_from_xml(item, "link"),
                apply_url=text_from_xml(item, "link"),
                location=location_from_text(description),
                job_type=job_type_from_text(f"{raw_title} {description} {' '.join(categories)}"),
                salary=salary_from_text(description),
                published_at=parse_iso_datetime(text_from_xml(item, "pubDate")),
                description=description,
                tags=categories,
            )
        )
    return jobs


def source_himalayas(config: SearchConfig) -> list[Job]:
    query = "python" if "python" in config.keywords else config.keywords[0]
    params: dict[str, Any] = {
        "q": query,
        "sort": "recent",
        "page": 1,
    }
    if config.country:
        params["country"] = config.country
        params["worldwide"] = True

    data = http_get_json("https://himalayas.app/jobs/api/search", params=params)
    jobs: list[Job] = []
    for item in data.get("jobs", [])[: max(config.per_source_limit, 20)]:
        locations = item.get("locationRestrictions") or []
        if locations:
            location = ", ".join(
                normalize_space(location.get("name") or "")
                for location in locations
                if isinstance(location, dict)
            )
            location = location or "Worldwide"
        else:
            location = "Worldwide"

        min_salary = item.get("minSalary")
        max_salary = item.get("maxSalary")
        currency = item.get("currency") or ""
        salary = ""
        if min_salary or max_salary:
            salary = f"{currency} {min_salary or '?'}-{max_salary or '?'}"

        tags = [
            normalize_space(str(tag))
            for tag in (item.get("categories") or []) + (item.get("parentCategories") or [])
            if tag
        ]

        jobs.append(
            Job(
                source="Himalayas",
                source_id=str(item.get("guid") or ""),
                title=normalize_space(item.get("title") or ""),
                company=normalize_space(item.get("companyName") or ""),
                url=item.get("applicationLink") or "",
                apply_url=item.get("applicationLink") or "",
                location=location,
                job_type=normalize_space(item.get("employmentType") or ""),
                salary=salary,
                published_at=parse_iso_datetime(item.get("pubDate")),
                description=strip_html(
                    item.get("excerpt") or item.get("description") or ""
                ),
                tags=tags,
            )
        )
    return jobs


WORKANA_BASE_URL = "https://www.workana.com/jobs"
WORKANA_LANGUAGES = "pt,en,es"
WORKANA_COUNTRY_ALIASES = {
    "BRASIL": "BR",
    "BRAZIL": "BR",
}


def source_workana(config: SearchConfig) -> list[Job]:
    keywords = parse_terms(config.keywords)
    query = "python" if "python" in keywords else keywords[0]
    skill = workana_skill_slug(query)
    if not skill:
        return []

    target = max(config.per_source_limit, 1)
    pages_to_fetch = max(1, min(5, (target + 19) // 20))
    jobs: list[Job] = []
    country = normalize_workana_country(config.country)

    for page in range(1, pages_to_fetch + 1):
        params: dict[str, Any] = {
            "category": "it-programming",
            "language": WORKANA_LANGUAGES,
            "skills": skill,
            "page": page,
        }
        if country:
            params["country"] = country

        try:
            body = http_get_bytes(WORKANA_BASE_URL, params=params)
        except ScraperError:
            if jobs:
                break
            raise

        page_jobs = parse_workana_results(body.decode("utf-8", errors="replace"))
        if not page_jobs:
            break
        jobs.extend(page_jobs)
        if len(jobs) >= target:
            break

    return jobs[:target]


def workana_skill_slug(term: str) -> str:
    folded = fold_accents(term.lower())
    return re.sub(r"[^a-z0-9]+", "-", folded).strip("-")


def normalize_workana_country(country: Optional[str]) -> Optional[str]:
    if not country:
        return None
    normalized = fold_accents(country).strip().upper()
    return WORKANA_COUNTRY_ALIASES.get(normalized, normalized)


def parse_workana_results(page_html: str) -> list[Job]:
    payload = extract_workana_results_payload(page_html)
    results = payload.get("results", []) if isinstance(payload, dict) else []
    jobs: list[Job] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        job = workana_item_to_job(item)
        if job.title and job.url:
            jobs.append(job)
    return jobs


def extract_workana_results_payload(page_html: str) -> dict[str, Any]:
    parser = _WorkanaInitialResultsParser()
    try:
        parser.feed(page_html)
    except Exception:
        pass

    raw_payload = parser.results_initials
    if not raw_payload:
        match = re.search(r":results-initials='([^']+)'", page_html)
        raw_payload = match.group(1) if match else ""

    if not raw_payload:
        raise ScraperError("Workana page did not include initial results")

    try:
        payload = json.loads(html.unescape(raw_payload))
    except json.JSONDecodeError as exc:
        raise ScraperError("Workana returned invalid initial results") from exc

    if not isinstance(payload, dict):
        raise ScraperError("Workana returned unexpected initial results")
    return payload


def workana_item_to_job(item: dict[str, Any]) -> Job:
    slug = normalize_space(str(item.get("slug") or ""))
    title_html = str(item.get("title") or "")
    title = workana_title_from_html(title_html)
    url = workana_url_from_title(title_html, slug)
    description = strip_html(
        item.get("description") or item.get("shortDescription") or ""
    )
    client_country = strip_html(str(item.get("country") or ""))
    location = "Remote"
    if client_country:
        location = f"Remote; client: {client_country}"

    job_type = "freelance, hourly" if item.get("isHourly") else "freelance, fixed-price"
    tags = [
        normalize_space(str(skill.get("anchorText") or ""))
        for skill in item.get("skills") or []
        if isinstance(skill, dict) and skill.get("anchorText")
    ]

    return Job(
        source="Workana",
        source_id=slug or normalize_url(url),
        title=title,
        company=normalize_space(str(item.get("authorName") or "")),
        url=url,
        apply_url=url,
        location=location,
        job_type=job_type,
        salary=normalize_space(str(item.get("budget") or "")),
        published_at=parse_workana_datetime(
            item.get("postedDate") or item.get("publishedDate")
        ),
        description=description,
        tags=tags,
    )


def workana_title_from_html(value: str) -> str:
    text = html.unescape(value or "")
    match = re.search(r"\btitle=(['\"])(.*?)\1", text, flags=re.DOTALL)
    if match:
        return normalize_space(html.unescape(match.group(2)))
    return strip_html(text)


def workana_url_from_title(value: str, slug: str) -> str:
    text = html.unescape(value or "")
    match = re.search(r"\bhref=(['\"])(.*?)\1", text, flags=re.DOTALL)
    href = html.unescape(match.group(2)) if match else ""
    if href == "#":
        href = ""
    if not href and slug:
        href = f"/job/{slug}"
    return urllib.parse.urljoin("https://www.workana.com", href)


def parse_workana_datetime(
    value: Any,
    now: Optional[dt.datetime] = None,
) -> Optional[str]:
    text = normalize_space(strip_html(str(value or "")))
    if not text:
        return None

    folded = fold_accents(text).lower()
    folded = re.sub(r"^(publicado|published|posted)(\s+on)?\s*:?\s*", "", folded)

    reference = now or dt.datetime.now(dt.timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=dt.timezone.utc)
    else:
        reference = reference.astimezone(dt.timezone.utc)

    if any(term in folded for term in ("agora", "hoje", "today", "just now")):
        return reference.isoformat()
    if any(term in folded for term in ("ontem", "ayer", "yesterday")):
        return (reference - dt.timedelta(days=1)).isoformat()

    match = re.search(r"(\d+)\s+([a-z]+)", folded)
    if not match:
        return parse_iso_datetime(value)

    amount = int(match.group(1))
    unit = match.group(2)
    if unit.startswith("min") or unit in {"m"}:
        delta = dt.timedelta(minutes=amount)
    elif unit.startswith(("hora", "hour")) or unit in {"h", "hr", "hrs"}:
        delta = dt.timedelta(hours=amount)
    elif unit.startswith(("dia", "day")) or unit in {"d"}:
        delta = dt.timedelta(days=amount)
    elif unit.startswith(("semana", "week")) or unit in {"w"}:
        delta = dt.timedelta(weeks=amount)
    elif unit.startswith(("mes", "month")):
        delta = dt.timedelta(days=amount * 30)
    elif unit.startswith(("ano", "year")):
        delta = dt.timedelta(days=amount * 365)
    else:
        return parse_iso_datetime(value)

    return (reference - delta).isoformat()


SOURCE_FETCHERS: dict[str, Callable[[SearchConfig], list[Job]]] = {
    "remotive": source_remotive,
    "remoteok": source_remoteok,
    "wwr": source_weworkremotely,
    "himalayas": source_himalayas,
    "workana": source_workana,
}


def text_from_xml(item: ET.Element, tag: str) -> str:
    child = item.find(tag)
    if child is None or child.text is None:
        return ""
    return normalize_space(child.text)


def split_company_title(raw_title: str) -> tuple[str, str]:
    title = normalize_space(raw_title)
    if ":" in title:
        company, role = title.split(":", 1)
        return normalize_space(company), normalize_space(role)
    if " - " in title:
        company, role = title.split(" - ", 1)
        return normalize_space(company), normalize_space(role)
    return "", title


def job_type_from_text(text: str) -> str:
    lowered = text.lower()
    found = [term for term in FREELANCE_TERMS + FULL_TIME_TERMS if term in lowered]
    return ", ".join(dict.fromkeys(found))


def salary_from_text(text: str) -> str:
    match = re.search(
        r"(?i)(?:USD|US\$|\$|EUR|GBP)\s?[0-9][0-9,.\s]*(?:-|to|–)\s?"
        r"(?:USD|US\$|\$|EUR|GBP)?\s?[0-9][0-9,.\s]*",
        text,
    )
    return normalize_space(match.group(0)) if match else ""


def location_from_text(text: str) -> str:
    lowered = text.lower()
    known = [
        "anywhere in the world",
        "worldwide",
        "latin america",
        "latam",
        "brazil",
        "americas",
        "europe",
        "usa",
    ]
    for item in known:
        if item in lowered:
            return item.title()
    return ""


def score_and_filter_jobs(jobs: Iterable[Job], config: SearchConfig) -> list[Job]:
    results: list[Job] = []
    keywords = parse_terms(config.keywords)
    freelance_terms = parse_terms(FREELANCE_TERMS)

    for job in jobs:
        text = job.search_text
        matched_keywords = [term for term in keywords if term in text]
        matched_freelance = [term for term in freelance_terms if term in text]

        if not matched_keywords:
            continue
        if config.strict_freelance and not matched_freelance:
            continue
        if not matches_level_filter(job, config.level):
            continue

        score = 0
        title_text = job.title.lower()
        tag_text = " ".join(job.tags).lower()
        matched_level = matched_lower_level_terms(job)

        for term in matched_keywords:
            score += 10
            if term in title_text:
                score += 20
            if term in tag_text:
                score += 10

        if "python" in matched_keywords:
            score += 25
        if matched_freelance:
            score += 30
            if any(term in job.job_type.lower() for term in matched_freelance):
                score += 15
        elif any(term in job.job_type.lower() for term in FULL_TIME_TERMS):
            score -= 6

        if matched_level:
            score += 20
            if any(term in title_text for term in matched_level):
                score += 15
        if config.level == "any" and is_senior_role(job):
            score -= 25

        if job.salary:
            score += 4
        if is_recent(job.published_at, days=7):
            score += 8
        elif is_recent(job.published_at, days=30):
            score += 3

        job.score = score
        job.matched_terms = sorted(
            dict.fromkeys(matched_keywords + matched_freelance + matched_level)
        )
        job.freelance_like = bool(matched_freelance)
        results.append(job)

    deduped = dedupe_jobs(results)
    return sorted(
        deduped,
        key=lambda item: (item.score, item.published_at or ""),
        reverse=True,
    )


def is_recent(value: Optional[str], days: int) -> bool:
    if not value:
        return False
    try:
        published = dt.datetime.fromisoformat(value)
    except ValueError:
        return False
    if published.tzinfo is None:
        published = published.replace(tzinfo=dt.timezone.utc)
    now = dt.datetime.now(dt.timezone.utc)
    return now - published.astimezone(dt.timezone.utc) <= dt.timedelta(days=days)


def dedupe_jobs(jobs: Iterable[Job]) -> list[Job]:
    by_key: dict[str, Job] = {}
    by_role: dict[str, str] = {}
    for job in jobs:
        key = job.fingerprint
        role_key = normalize_space(
            f"{job.source}:{job.company}:{job.title}:{job.job_type}"
        ).lower()
        if role_key in by_role:
            key = by_role[role_key]
        else:
            by_role[role_key] = key

        current = by_key.get(key)
        if current is None or job.score > current.score:
            by_key[key] = job
    return list(by_key.values())


def fetch_all_sources(config: SearchConfig) -> tuple[list[Job], list[str]]:
    selected = config.sources or list(SOURCE_FETCHERS)
    jobs: list[Job] = []
    errors: list[str] = []
    for source_name in selected:
        fetcher = SOURCE_FETCHERS[source_name]
        try:
            jobs.extend(fetcher(config))
        except Exception as exc:
            errors.append(f"{source_name}: {exc}")
    return jobs, errors


def init_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS jobs (
                fingerprint TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                source_id TEXT,
                title TEXT NOT NULL,
                company TEXT,
                url TEXT,
                score INTEGER NOT NULL,
                first_seen TEXT NOT NULL,
                last_seen TEXT NOT NULL,
                payload TEXT NOT NULL
            )
            """
        )


def save_jobs(db_path: Path, jobs: Iterable[Job]) -> list[Job]:
    init_db(db_path)
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    new_jobs: list[Job] = []

    with sqlite3.connect(db_path) as conn:
        for job in jobs:
            payload = json.dumps(job.to_dict(), ensure_ascii=False)
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO jobs (
                    fingerprint, source, source_id, title, company, url,
                    score, first_seen, last_seen, payload
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job.fingerprint,
                    job.source,
                    job.source_id,
                    job.title,
                    job.company,
                    job.url,
                    job.score,
                    now,
                    now,
                    payload,
                ),
            )
            if cursor.rowcount:
                new_jobs.append(job)
            else:
                conn.execute(
                    """
                    UPDATE jobs
                    SET last_seen = ?, score = ?, payload = ?
                    WHERE fingerprint = ?
                    """,
                    (now, job.score, payload, job.fingerprint),
                )
    return new_jobs


def export_json(path: Path, jobs: Iterable[Job]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = [job.to_dict() for job in jobs]
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def export_csv(path: Path, jobs: Iterable[Job]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [job.to_dict() for job in jobs]
    fieldnames = [
        "score",
        "source",
        "title",
        "company",
        "level",
        "job_type",
        "location",
        "salary",
        "published_at",
        "matched_terms",
        "url",
        "apply_url",
        "freelance_like",
        "description",
        "fingerprint",
        "source_id",
        "tags",
    ]
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "") for key in fieldnames})


def notify_telegram(jobs: list[Job], dry_run: bool = False) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id or not jobs:
        return

    lines = ["Novas vagas Python/freela encontradas:"]
    for job in jobs[:10]:
        lines.extend(
            [
                "",
                f"{job.title} - {job.company or 'Empresa nao informada'}",
                f"{job.source} | score {job.score} | {job.location or 'remoto'}",
                job.url,
            ]
        )
    text = "\n".join(lines)
    if dry_run:
        print(text)
        return

    http_get_json(
        f"https://api.telegram.org/bot{token}/sendMessage",
        params={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
    )


def notify_email(jobs: list[Job], max_results: int = 20) -> None:
    if not jobs:
        return

    smtp_host = os.getenv("EMAIL_SMTP_HOST")
    smtp_port = int(os.getenv("EMAIL_SMTP_PORT") or "587")
    smtp_user = os.getenv("EMAIL_SMTP_USER")
    smtp_password = os.getenv("EMAIL_SMTP_PASSWORD")
    sender = os.getenv("EMAIL_FROM") or smtp_user
    recipients = parse_email_list(os.getenv("EMAIL_TO", ""))

    missing = [
        name
        for name, value in {
            "EMAIL_SMTP_HOST": smtp_host,
            "EMAIL_SMTP_USER": smtp_user,
            "EMAIL_SMTP_PASSWORD": smtp_password,
            "EMAIL_FROM ou EMAIL_SMTP_USER": sender,
            "EMAIL_TO": recipients,
        }.items()
        if not value
    ]
    if missing:
        raise ScraperError(
            "Configuracao de e-mail incompleta. Faltando: " + ", ".join(missing)
        )

    selected = jobs[:max_results]
    message = EmailMessage()
    message["Subject"] = f"{len(jobs)} nova(s) vaga(s) Python/freela encontradas"
    message["From"] = sender
    message["To"] = ", ".join(recipients)
    message.set_content(build_email_body(selected, total=len(jobs)))

    use_ssl = env_bool("EMAIL_USE_SSL", default=False)
    use_tls = env_bool("EMAIL_USE_TLS", default=not use_ssl)
    if use_ssl:
        context = ssl.create_default_context()
        with smtplib.SMTP_SSL(smtp_host, smtp_port, context=context, timeout=30) as smtp:
            smtp.login(smtp_user, smtp_password)
            smtp.send_message(message)
    else:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=30) as smtp:
            smtp.ehlo()
            if use_tls:
                smtp.starttls(context=ssl.create_default_context())
                smtp.ehlo()
            smtp.login(smtp_user, smtp_password)
            smtp.send_message(message)


def parse_email_list(value: str) -> list[str]:
    return [
        item.strip()
        for item in re.split(r"[,;\n]+", value or "")
        if item.strip()
    ]


def build_email_body(jobs: list[Job], total: int) -> str:
    lines = [
        f"Foram encontradas {total} nova(s) vaga(s).",
        "Abaixo estao as melhores por pontuacao:",
    ]
    for index, job in enumerate(jobs, start=1):
        lines.extend(
            [
                "",
                f"{index}. [{job.score}] {job.title}",
                f"Empresa: {job.company or 'Nao informada'}",
                f"Fonte: {job.source}",
                f"Nivel: {infer_job_level(job)}",
                f"Tipo: {job.job_type or 'n/d'}",
                f"Local: {job.location or 'n/d'}",
                f"Salario: {job.salary or 'n/d'}",
                f"Match: {', '.join(job.matched_terms) or 'n/d'}",
                f"Link: {job.url or job.apply_url}",
                f"Resumo: {compact_description(job.description, max_len=360)}",
            ]
        )
    return "\n".join(lines)


def print_jobs(jobs: list[Job], max_results: int, title: str = "Resultados") -> None:
    print(f"\n{title}: {len(jobs)} vaga(s)")
    for index, job in enumerate(jobs[:max_results], start=1):
        company = f" at {job.company}" if job.company else ""
        print(f"\n{index}. [{job.score}] {job.title}{company}")
        print(
            f"   Fonte: {job.source} | Nivel: {infer_job_level(job)} | "
            f"Tipo: {job.job_type or 'n/d'}"
        )
        print(f"   Local: {job.location or 'n/d'} | Salario: {job.salary or 'n/d'}")
        print(f"   Match: {', '.join(job.matched_terms) or 'n/d'}")
        print(f"   Link: {job.url or job.apply_url}")


def run_once(args: argparse.Namespace) -> int:
    config = SearchConfig(
        keywords=parse_terms(args.keywords),
        per_source_limit=args.per_source_limit,
        strict_freelance=args.strict_freelance,
        country=args.country,
        sources=args.source,
        level=args.level,
    )
    raw_jobs, errors = fetch_all_sources(config)
    jobs = score_and_filter_jobs(raw_jobs, config)

    if args.json:
        export_json(Path(args.json), jobs)
    if args.csv:
        export_csv(Path(args.csv), jobs)

    new_jobs: list[Job] = []
    if not args.no_save:
        new_jobs = save_jobs(Path(args.db), jobs)

    print_jobs(jobs, args.max_results)
    if not args.no_save:
        print(f"\nNovas no banco: {len(new_jobs)}")
    if errors:
        print("\nFontes com erro:", file=sys.stderr)
        for error in errors:
            print(f"- {error}", file=sys.stderr)

    notification_jobs = jobs[: args.max_results] if args.no_save else new_jobs[: args.max_results]
    if args.notify:
        notify_telegram(notification_jobs)
    if args.email:
        notify_email(notification_jobs, max_results=args.max_results)

    if jobs:
        return 0
    if errors:
        return 1
    return 0 if args.allow_empty else 2


def watch(args: argparse.Namespace) -> int:
    print(
        f"Monitorando a cada {args.interval_minutes} minuto(s). "
        "Pressione Ctrl+C para parar."
    )
    while True:
        try:
            status = run_once(args)
            if status == 2:
                print("\nNenhuma vaga compativel nesta rodada.")
        except KeyboardInterrupt:
            print("\nMonitoramento encerrado.")
            return 0
        except Exception as exc:
            print(f"\nErro na rodada: {exc}", file=sys.stderr)
        time.sleep(args.interval_minutes * 60)


def list_sources(_: argparse.Namespace) -> int:
    print("Fontes disponiveis:")
    for name in SOURCE_FETCHERS:
        print(f"- {name}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scraper.py",
        description="Busca vagas remotas/freela de programacao Python.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    def add_common_flags(command: argparse.ArgumentParser) -> None:
        command.add_argument(
            "--keywords",
            default=",".join(DEFAULT_KEYWORDS),
            help="Termos separados por virgula. Padrao: stack Python.",
        )
        command.add_argument(
            "--strict-freelance",
            action="store_true",
            help="Mostra somente vagas com sinal claro de freela/contrato.",
        )
        command.add_argument(
            "--level",
            choices=["below-senior", "entry", "junior", "mid", "any"],
            default="below-senior",
            help=(
                "Filtro de senioridade. Padrao: below-senior "
                "(remove senior/lead/staff/principal)."
            ),
        )
        command.add_argument(
            "--country",
            default=None,
            help="Filtro de pais quando a fonte suportar. Ex.: BR ou Brazil.",
        )
        command.add_argument(
            "--source",
            choices=sorted(SOURCE_FETCHERS),
            action="append",
            help="Fonte especifica. Pode repetir. Padrao: todas.",
        )
        command.add_argument(
            "--per-source-limit",
            type=int,
            default=40,
            help="Limite aproximado por fonte.",
        )
        command.add_argument("--max-results", type=int, default=20)
        command.add_argument("--db", default=str(DEFAULT_DB_PATH))
        command.add_argument("--json", default=str(DEFAULT_JSON_PATH))
        command.add_argument("--csv", default=str(DEFAULT_CSV_PATH))
        command.add_argument("--no-save", action="store_true")
        command.add_argument(
            "--allow-empty",
            action="store_true",
            help="Retorna codigo 0 quando a busca roda bem mas nao encontra vagas.",
        )
        command.add_argument(
            "--notify",
            action="store_true",
            help="Envia novas vagas para Telegram se as env vars estiverem configuradas.",
        )
        command.add_argument(
            "--email",
            action="store_true",
            help="Envia novas vagas por e-mail usando data/.env ou env vars.",
        )

    run_parser = subparsers.add_parser("run", help="Executa uma busca agora.")
    add_common_flags(run_parser)
    run_parser.set_defaults(func=run_once)

    watch_parser = subparsers.add_parser("watch", help="Roda em loop.")
    add_common_flags(watch_parser)
    watch_parser.add_argument("--interval-minutes", type=int, default=360)
    watch_parser.set_defaults(func=watch)

    sources_parser = subparsers.add_parser("sources", help="Lista fontes.")
    sources_parser.set_defaults(func=list_sources)

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    load_env_file()
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
