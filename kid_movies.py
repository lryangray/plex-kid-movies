#!/usr/bin/env python3
"""
Plex Kid-Safe Movie Library Builder

Audits a Plex movie library for age-appropriate content using IMDb parental
guide data, then creates hard links for approved movies in a separate folder.

Usage:
    python kid_movies.py audit    # Scan library, classify movies, review
    python kid_movies.py link     # Create/remove hard links based on decisions
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path
from datetime import date

import requests
import yaml

SCRIPT_DIR = Path(__file__).parent
DECISIONS_FILE = SCRIPT_DIR / "kid-movies-decisions.json"
SEVERITY_ORDER = ["None", "Mild", "Moderate", "Severe"]


# ---------------------------------------------------------------------------
# Config / decisions helpers
# ---------------------------------------------------------------------------

def load_config():
    """Load config.yaml, exit with helpful error if missing."""
    config_path = SCRIPT_DIR / "config.yaml"
    if not config_path.exists():
        print("ERROR: config.yaml not found.")
        print("Copy config.yaml.example to config.yaml and fill in your values.")
        sys.exit(1)
    with open(config_path) as f:
        return yaml.safe_load(f)


def load_decisions():
    """Load kid-movies-decisions.json or return empty structure."""
    if DECISIONS_FILE.exists():
        with open(DECISIONS_FILE) as f:
            return json.load(f)
    return {"approved": {}, "rejected": {}}


def save_decisions(decisions):
    """Write decisions JSON."""
    with open(DECISIONS_FILE, "w") as f:
        json.dump(decisions, f, indent=2)


def severity_exceeds(actual, threshold):
    """Return True if actual severity exceeds the allowed threshold."""
    if actual not in SEVERITY_ORDER or threshold not in SEVERITY_ORDER:
        return False
    return SEVERITY_ORDER.index(actual) > SEVERITY_ORDER.index(threshold)


def severity_at_threshold(actual, threshold):
    """Return True if actual severity is exactly at the threshold."""
    if actual not in SEVERITY_ORDER or threshold not in SEVERITY_ORDER:
        return False
    return SEVERITY_ORDER.index(actual) == SEVERITY_ORDER.index(threshold)


# ---------------------------------------------------------------------------
# Plex API functions
# ---------------------------------------------------------------------------

def plex_get(config, endpoint, params=None):
    """Make an authenticated GET request to the Plex API."""
    url = f"{config['plex']['url']}{endpoint}"
    headers = {
        "X-Plex-Token": config["plex"]["token"],
        "Accept": "application/json",
    }
    resp = requests.get(url, headers=headers, params=params, timeout=30)
    resp.raise_for_status()
    return resp.json()


def plex_get_section_key(config):
    """Find the library section key for the movies library."""
    data = plex_get(config, "/library/sections")
    for directory in data["MediaContainer"]["Directory"]:
        if directory["title"] == config["plex"]["movies_library"]:
            return directory["key"]
    print(f"ERROR: Library '{config['plex']['movies_library']}' not found.")
    print("Available libraries:")
    for d in data["MediaContainer"]["Directory"]:
        print(f"  - {d['title']} (type: {d['type']})")
    sys.exit(1)


def plex_get_kids_section_key(config):
    """Find the library section key for the kids library (for scan trigger)."""
    data = plex_get(config, "/library/sections")
    for directory in data["MediaContainer"]["Directory"]:
        if directory["title"] == config["plex"]["kids_library"]:
            return directory["key"]
    return None


def plex_get_all_movies(config, section_key):
    """Get all movies from a Plex library section with external GUIDs."""
    data = plex_get(config, f"/library/sections/{section_key}/all",
                    params={"includeGuids": 1})
    movies = []
    for item in data["MediaContainer"]["Metadata"]:
        imdb_id = None
        tmdb_id = None
        for guid in item.get("Guid", []):
            if guid["id"].startswith("imdb://"):
                imdb_id = guid["id"].replace("imdb://", "")
            elif guid["id"].startswith("tmdb://"):
                tmdb_id = guid["id"].replace("tmdb://", "")

        # Get file path from Media > Part
        file_path = None
        for media in item.get("Media", []):
            for part in media.get("Part", []):
                file_path = part.get("file")
                break
            if file_path:
                break

        movies.append({
            "rating_key": item["ratingKey"],
            "title": item.get("title", "Unknown"),
            "year": item.get("year"),
            "content_rating": item.get("contentRating", ""),
            "imdb_id": imdb_id,
            "tmdb_id": tmdb_id,
            "file_path": file_path,
        })
    return movies


def plex_scan_library(config, section_key):
    """Trigger a Plex library scan."""
    url = f"{config['plex']['url']}/library/sections/{section_key}/refresh"
    headers = {"X-Plex-Token": config["plex"]["token"]}
    requests.get(url, headers=headers, timeout=10)


# ---------------------------------------------------------------------------
# IMDb parental guide functions
# ---------------------------------------------------------------------------

def get_imdb_parental_guide(imdb_id):
    """Fetch IMDb parental guide severity ratings for a movie.

    Returns dict like:
    {
        "Sex & Nudity": "Moderate",
        "Violence & Gore": "Mild",
        "Profanity": "Mild",
        "Alcohol, Drugs & Smoking": "None",
        "Frightening & Intense Scenes": "Mild"
    }
    Returns None if data unavailable.
    """
    try:
        from imdb import Cinemagoer
        ia = Cinemagoer()
        # Strip the 'tt' prefix if present
        movie_id = imdb_id.lstrip("t")
        movie = ia.get_movie(movie_id, info=["parents guide"])
        guide = movie.get("parents guide")
        if not guide:
            return None

        # Try to get severity from the advisory votes instead.
        advisory = movie.get("advisory votes")
        if advisory:
            result = {}
            for category, votes in advisory.items():
                # votes is typically like: {'None': 5, 'Mild': 10, 'Moderate': 3, 'Severe': 1}
                # The official severity is the one with the most votes (median on IMDb)
                if isinstance(votes, dict):
                    best = max(votes, key=votes.get)
                    result[category] = best
            if result:
                return result

        return None
    except Exception:
        return None


# Category name mapping: config key -> IMDb category name
CATEGORY_MAP = {
    "sex_nudity": "Sex & Nudity",
    "violence": "Violence & Gore",
    "profanity": "Profanity",
    "alcohol_drugs": "Alcohol, Drugs & Smoking",
    "frightening": "Frightening & Intense Scenes",
}


def classify_movie(parental_guide, filters):
    """Classify a movie as approved/rejected/review based on parental guide data.

    Returns: ("approved" | "rejected" | "review", reason_string)
    """
    if not parental_guide:
        return "review", "No parental guide data available"

    review_reasons = []

    for config_key, imdb_category in CATEGORY_MAP.items():
        threshold = filters.get(config_key, "Mild")
        actual = parental_guide.get(imdb_category, "None")

        if severity_exceeds(actual, threshold):
            return "rejected", f"{imdb_category}: {actual} (threshold: {threshold})"

        if severity_at_threshold(actual, threshold) and threshold != "None":
            review_reasons.append(f"{imdb_category}: {actual}")

    if review_reasons:
        return "review", "; ".join(review_reasons)

    return "approved", "All categories within thresholds"


# ---------------------------------------------------------------------------
# Commands (stubs — to be implemented in later tasks)
# ---------------------------------------------------------------------------

def cmd_audit(config):
    """Scan Plex library, classify movies, and interactively review flagged ones."""
    decisions = load_decisions()
    filters = config.get("filters", {})

    # Fetch all movies from Plex
    print("Fetching movies from Plex...")
    section_key = plex_get_section_key(config)
    all_movies = plex_get_all_movies(config, section_key)
    print(f"Found {len(all_movies)} movies in library.")

    # Filter to kid-appropriate ratings only
    allowed_ratings = {"G", "PG", "TV-G", "TV-Y", "TV-Y7", "TV-PG"}
    filtered = [m for m in all_movies if m["content_rating"] in allowed_ratings]
    skipped_rating = len(all_movies) - len(filtered)
    print(f"  {len(filtered)} with G/PG/TV-G/TV-Y/TV-Y7/TV-PG ratings ({skipped_rating} skipped)")

    # Skip movies already decided
    already_decided = set(decisions["approved"].keys()) | set(decisions["rejected"].keys())
    to_process = [m for m in filtered
                  if (m["imdb_id"] and m["imdb_id"] not in already_decided)
                  or not m["imdb_id"]]
    skipped_decided = len(filtered) - len(to_process)
    print(f"  {skipped_decided} already decided (skipping)")
    print(f"  {len(to_process)} to process\n")

    auto_approved = 0
    auto_rejected = 0
    needs_review = []

    for i, movie in enumerate(to_process, 1):
        title = movie["title"]
        year = movie.get("year", "????")
        imdb_id = movie["imdb_id"]

        print(f"[{i}/{len(to_process)}] {title} ({year})...", end=" ")

        if not imdb_id:
            reason = "No IMDb ID available"
            print(f"REVIEW - {reason}")
            needs_review.append({**movie, "reason": reason})
            continue

        guide = get_imdb_parental_guide(imdb_id)
        result, reason = classify_movie(guide, filters)

        if result == "approved":
            print(f"APPROVED - {reason}")
            decisions["approved"][imdb_id] = {
                "title": title,
                "year": year,
                "rating": movie["content_rating"],
                "reason": reason,
                "date": str(date.today()),
            }
            auto_approved += 1
        elif result == "rejected":
            print(f"REJECTED - {reason}")
            decisions["rejected"][imdb_id] = {
                "title": title,
                "year": year,
                "rating": movie["content_rating"],
                "reason": reason,
                "date": str(date.today()),
            }
            auto_rejected += 1
        else:
            print(f"REVIEW - {reason}")
            needs_review.append({**movie, "reason": reason})

        # Save after each classification so progress is not lost
        save_decisions(decisions)
        time.sleep(0.5)

    print(f"\n--- Summary ---")
    print(f"  Auto-approved: {auto_approved}")
    print(f"  Auto-rejected: {auto_rejected}")
    print(f"  Needs review:  {len(needs_review)}")

    # Interactive review loop
    if needs_review:
        print(f"\n--- Interactive Review ({len(needs_review)} movies) ---\n")
        reviewed_approved = 0
        reviewed_rejected = 0
        reviewed_skipped = 0

        for movie in needs_review:
            title = movie["title"]
            year = movie.get("year", "????")
            rating = movie["content_rating"]
            imdb_id = movie.get("imdb_id")
            reason = movie["reason"]

            print(f"  Title:   {title} ({year})")
            print(f"  Rating:  {rating}")
            print(f"  Reason:  {reason}")
            if imdb_id:
                print(f"  IMDb:    https://www.imdb.com/title/{imdb_id}/parentalguide")
            print()

            while True:
                choice = input("  [a]pprove / [r]eject / [s]kip: ").strip().lower()
                if choice in ("a", "r", "s"):
                    break
                print("  Invalid choice. Enter a, r, or s.")

            key = imdb_id if imdb_id else f"no-imdb-{title}-{year}"

            if choice == "a":
                decisions["approved"][key] = {
                    "title": title,
                    "year": year,
                    "rating": rating,
                    "reason": f"Manual approval ({reason})",
                    "date": str(date.today()),
                }
                reviewed_approved += 1
                print("  -> Approved\n")
            elif choice == "r":
                decisions["rejected"][key] = {
                    "title": title,
                    "year": year,
                    "rating": rating,
                    "reason": f"Manual rejection ({reason})",
                    "date": str(date.today()),
                }
                reviewed_rejected += 1
                print("  -> Rejected\n")
            else:
                reviewed_skipped += 1
                print("  -> Skipped (will appear again next run)\n")

            save_decisions(decisions)

        print(f"\n--- Review Results ---")
        print(f"  Approved: {reviewed_approved}")
        print(f"  Rejected: {reviewed_rejected}")
        print(f"  Skipped:  {reviewed_skipped}")

    save_decisions(decisions)

    total_approved = len(decisions["approved"])
    total_rejected = len(decisions["rejected"])
    print(f"\n--- Totals ---")
    print(f"  Total approved: {total_approved}")
    print(f"  Total rejected: {total_rejected}")
    print(f"\nRun 'python kid_movies.py link' to create hard links")


def cmd_link(config, dry_run=False):
    """Create hard links for approved movies and remove stale ones."""
    decisions = load_decisions()
    approved = decisions.get("approved", {})

    if not approved:
        print("No approved movies found. Run 'python kid_movies.py audit' first.")
        return

    movies_dir = Path(config["paths"]["movies"])
    kids_dir = Path(config["paths"]["kid_movies"])

    if not movies_dir.exists():
        print(f"ERROR: Movies directory not found: {movies_dir}")
        sys.exit(1)

    if dry_run:
        print("=== DRY RUN — no changes will be made ===\n")

    if not kids_dir.exists():
        if dry_run:
            print(f"Would create directory: {kids_dir}")
        else:
            kids_dir.mkdir(parents=True, exist_ok=True)
            print(f"Created directory: {kids_dir}")

    # Fetch all movies from Plex to map imdb_id -> file_path
    print("Fetching movie list from Plex...")
    section_key = plex_get_section_key(config)
    all_movies = plex_get_all_movies(config, section_key)

    imdb_to_movie = {}
    for movie in all_movies:
        if movie["imdb_id"] and movie["file_path"]:
            imdb_to_movie[movie["imdb_id"]] = movie

    print(f"Found {len(approved)} approved movies, {len(imdb_to_movie)} with file paths\n")

    # Track which folder names are approved (for cleanup)
    approved_folder_names = set()
    created = 0
    skipped = 0

    for imdb_id, info in approved.items():
        movie = imdb_to_movie.get(imdb_id)
        if not movie or not movie["file_path"]:
            skipped += 1
            continue

        source_file = Path(movie["file_path"])
        source_folder = source_file.parent

        # Compute relative path from movies_dir to the movie folder
        try:
            rel_path = source_folder.relative_to(movies_dir)
        except ValueError:
            print(f"  SKIP: {info['title']} - not under movies_dir")
            skipped += 1
            continue

        dest_folder = kids_dir / rel_path
        approved_folder_names.add(rel_path.as_posix())

        if dry_run:
            print(f"  Would link: {info['title']} ({info.get('year', '?')})")
            print(f"    {source_folder} -> {dest_folder}")
            # Count files that would be linked
            if source_folder.exists():
                file_count = sum(1 for f in source_folder.iterdir() if f.is_file())
                print(f"    ({file_count} files)")
            created += 1
        else:
            dest_folder.mkdir(parents=True, exist_ok=True)
            link_count = 0
            for src_file in source_folder.iterdir():
                if not src_file.is_file():
                    continue
                dest_file = dest_folder / src_file.name
                if dest_file.exists():
                    # Already linked, skip
                    continue
                try:
                    os.link(str(src_file), str(dest_file))
                    link_count += 1
                except OSError as e:
                    print(f"  WARN: Could not link {src_file.name}: {e}")
            if link_count > 0:
                print(f"  Linked: {info['title']} ({info.get('year', '?')}) - {link_count} files")
                created += 1
            else:
                skipped += 1

    print(f"\nLinks: {created} created, {skipped} skipped")

    # Cleanup: remove folders in kids_dir that are not in the approved set
    removed = 0
    if kids_dir.exists():
        for entry in sorted(kids_dir.iterdir()):
            if not entry.is_dir():
                continue
            try:
                rel = entry.relative_to(kids_dir).as_posix()
            except ValueError:
                continue
            if rel not in approved_folder_names:
                if dry_run:
                    print(f"  Would remove stale folder: {entry}")
                    removed += 1
                else:
                    # Delete all files in the folder, then the folder itself
                    for f in entry.iterdir():
                        if f.is_file():
                            f.unlink()
                    try:
                        entry.rmdir()
                        print(f"  Removed stale folder: {entry}")
                        removed += 1
                    except OSError as e:
                        print(f"  WARN: Could not remove {entry}: {e}")

    if removed:
        print(f"Cleanup: {removed} stale folders removed")

    # Trigger Plex library scan on kids library
    kids_key = plex_get_kids_section_key(config)
    if kids_key:
        if dry_run:
            print(f"\nWould trigger Plex library scan on '{config['plex']['kids_library']}'")
        else:
            print(f"\nTriggering Plex library scan on '{config['plex']['kids_library']}'...")
            plex_scan_library(config, kids_key)
            print("Scan triggered.")
    else:
        print(f"\nNote: Kids library '{config['plex']['kids_library']}' not found in Plex.")
        print("Create the library in Plex pointing to your kid_movies path, then re-run.")


# ---------------------------------------------------------------------------
# Main entrypoint
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Plex Kid-Safe Movie Library Builder")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("audit", help="Scan library and classify movies")

    link_parser = sub.add_parser("link", help="Create hard links for approved movies")
    link_parser.add_argument("--dry-run", action="store_true",
                             help="Show what would be done without making changes")

    args = parser.parse_args()
    config = load_config()

    if args.command == "audit":
        cmd_audit(config)
    elif args.command == "link":
        cmd_link(config, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
