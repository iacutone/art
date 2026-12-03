#!/usr/bin/env python3
"""
Weekly Photo Selector and Printer

Finds photos taken in the past week in Synology Photos on the NAS (the
default) or Amazon Photos, rates them on this Mac with Apple's Vision
framework, and prints the best one on the Canon PIXMA G620.

Settings live in ~/weekly-photo-selector/config.json (see DEFAULT_CONFIG);
any key left out uses the default below. Environment variables, or the same
KEY=value lines in ~/weekly-photo-selector/photo-selector.env, override
config.json (see ENV_OVERRIDES).
"""

import argparse
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import io

from PIL import Image, ImageCms, ImageOps

from photo_sources import SOURCES, Photo, PhotoSourceError, make_source
from vision_rating import VisionError, check_available, rate_image

SYSTEM_DIR = Path.home() / "weekly-photo-selector"
ENV_FILE = Path(os.environ.get("PHOTO_SELECTOR_ENV", SYSTEM_DIR / "photo-selector.env"))


def load_env_file(path: Path) -> None:
    """Read KEY=value lines into os.environ. Variables already set in the environment win.

    Parsed here rather than sourced by the shell, so values such as Amazon's
    "Atza|..." cookie need no quoting.
    """
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if value:
            os.environ.setdefault(key.strip(), value)


load_env_file(ENV_FILE)
CONFIG_PATH = Path(os.environ.get("PHOTO_SELECTOR_CONFIG", SYSTEM_DIR / "config.json"))

DEFAULT_CONFIG = {
    # "synology" (Synology Photos folders on the NAS) or "amazon" (Amazon Photos).
    "photo_source": "synology",
    # Sign-in cookies copied from a browser signed in to Amazon Photos (see README).
    # "cookies" (a dict of cookie name -> value), when set, is used instead of the file.
    "amazon_photos": {"cookies_file": str(SYSTEM_DIR / "amazon_cookies.json"), "cookies": None},
    # Synology Photos folders, used when photo_source is "synology".
    "photo_dirs": ["~/nas-home/Photos/MobileBackup", "~/nas-home/Photos/phockup"],
    # The NAS's SMB share, mounted at mount_point if it isn't mounted already.
    # user null means your Mac user name. host null turns auto-mounting off.
    # The password comes from the login Keychain (setup --configure saves it).
    "nas": {"host": "192.168.1.182", "user": None, "share": "home", "mount_point": "~/nas-home"},
    "metadata_dir": str(SYSTEM_DIR / "selections_metadata"),
    "log_dir": str(SYSTEM_DIR / "logs"),
    # Set by setup_canon_printer.sh; check with `lpstat -p`.
    "printer_name": "Canon_G620",
    # Passed to lpr as `-o key=value`; null values are skipped.
    # See `lpoptions -p <printer> -l` for valid values. "4x6.Borderless" prints
    # edge to edge; use "4x6" for white margins. Set either PageSize or media, not both.
    # MediaType null prints with the paper type registered on the printer. If
    # it's set and differs from what's registered (e.g. Com.canon.mtgr, Photo
    # Paper Plus Glossy II, while the printer has plain paper registered), the
    # printer stops and waits for a button press.
    "print_options": {"PageSize": "4x6.Borderless", "MediaType": None,
                      "print-scaling": "fill", "print-quality": "5", "media": None},
    # The paper's long-side/short-side ratio: 1.5 for 4x6, 1.4 for 5x7.
    "paper_aspect": 1.5,
    # How a photo of a different shape (iPhone photos are 4:3) goes on the paper:
    # "pad": the whole photo, centered, with even white space at both ends;
    # "crop": fills the paper, trimming equally from both ends;
    # null: send the photo as it is and let the printer place it.
    "fit_to_paper": "pad",
    # Resize to exactly this many pixels on the long side before printing
    # (paper's long side in inches x the printer's 600 dpi; 3600 for 4x6),
    # rather than leaving it to the printer's simpler scaler. Never enlarges.
    # null sends the photo at full resolution.
    "print_long_side_px": 3600,
    "max_photos_to_select": 1,
    "family_photo_focus": True,
    "min_family_score": 6,
    "prefer_multiple_people": True,
    "boost_children_photos": True,
    # Photos taken within this many seconds of an already-selected one are
    # treated as part of the same burst and skipped.
    "burst_window_seconds": 10,
    "skip_previously_printed": True,
    # Also consider photos taken up to this many days before the week if no
    # earlier run saw them, e.g. taken Thursday but backed up after Friday's
    # run. Photos an earlier run already rated don't compete again. 0 turns it off.
    "late_arrival_days": 7,
}

logger = logging.getLogger("photo_selector")

# Settings from the Ollama version, ignored with a warning instead of an error.
RETIRED_KEYS = {"vision_models", "ollama_url", "crop_to_aspect"}

# Environment variables that override config.json. Set them in the shell or
# in photo-selector.env.
ENV_OVERRIDES = {
    "PHOTO_SELECTOR_SOURCE": "photo_source: synology or amazon",
    "PHOTO_SELECTOR_PRINTER": "printer_name",
    "SYNOLOGY_PHOTO_DIRS": "photo_dirs, separated by ':'",
    "SYNOLOGY_NAS_HOST": "nas.host; empty in config.json turns auto-mounting off",
    "SYNOLOGY_NAS_USER": "nas.user",
    "SYNOLOGY_NAS_SHARE": "nas.share",
    "AMAZON_PHOTOS_SESSION_ID": "the session-id cookie",
    "AMAZON_PHOTOS_UBID": "the ubid-main (or ubid-acb<region>) cookie",
    "AMAZON_PHOTOS_AT": "the at-main (or at-acb<region>) cookie",
    "AMAZON_PHOTOS_REGION": "com (default) for amazon.com, else the cookie suffix, e.g. ca, uk, de",
    "AMAZON_PHOTOS_COOKIES_FILE": "amazon_photos.cookies_file, used when the cookie variables aren't set",
}
AMAZON_COOKIE_VARS = ("AMAZON_PHOTOS_SESSION_ID", "AMAZON_PHOTOS_UBID", "AMAZON_PHOTOS_AT")


def amazon_cookies_from_env() -> Optional[Dict[str, str]]:
    present = [v for v in AMAZON_COOKIE_VARS if os.environ.get(v)]
    if not present:
        return None
    missing = [v for v in AMAZON_COOKIE_VARS if v not in present]
    if missing:
        raise ValueError(f"Set all of {', '.join(AMAZON_COOKIE_VARS)}; missing {', '.join(missing)}")
    region = os.environ.get("AMAZON_PHOTOS_REGION", "com").strip().lower()
    suffix = "main" if region == "com" else f"acb{region}"
    return {
        "session-id": os.environ["AMAZON_PHOTOS_SESSION_ID"],
        f"ubid-{suffix}": os.environ["AMAZON_PHOTOS_UBID"],
        f"at-{suffix}": os.environ["AMAZON_PHOTOS_AT"],
    }


def apply_env_overrides(config: dict) -> None:
    env = os.environ
    if env.get("PHOTO_SELECTOR_SOURCE"):
        config["photo_source"] = env["PHOTO_SELECTOR_SOURCE"].strip().lower()
    if env.get("PHOTO_SELECTOR_PRINTER"):
        config["printer_name"] = env["PHOTO_SELECTOR_PRINTER"]
    if env.get("SYNOLOGY_PHOTO_DIRS"):
        config["photo_dirs"] = [d for d in env["SYNOLOGY_PHOTO_DIRS"].split(":") if d.strip()]
    nas = dict(config["nas"])
    for var, key in (("SYNOLOGY_NAS_HOST", "host"), ("SYNOLOGY_NAS_USER", "user"), ("SYNOLOGY_NAS_SHARE", "share")):
        if env.get(var):
            nas[key] = env[var].strip()
    config["nas"] = nas
    amazon = dict(config["amazon_photos"])
    if env.get("AMAZON_PHOTOS_COOKIES_FILE"):
        amazon["cookies_file"] = env["AMAZON_PHOTOS_COOKIES_FILE"]
    cookies = amazon_cookies_from_env()
    if cookies:
        amazon["cookies"] = cookies
    config["amazon_photos"] = amazon


def load_config(path: Path = CONFIG_PATH) -> dict:
    config = dict(DEFAULT_CONFIG)
    if path.exists():
        with open(path) as f:
            user_config = json.load(f)
        for key in RETIRED_KEYS & set(user_config):
            print(f"Note: ignoring '{key}' in {path}; it is no longer used (see the README)", file=sys.stderr)
            del user_config[key]
        unknown = set(user_config) - set(DEFAULT_CONFIG)
        if unknown:
            raise ValueError(f"Unknown keys in {path}: {sorted(unknown)}")
        for key, value in user_config.items():
            # Merge dict settings so e.g. {"print_options": {"media": ...}} keeps the other print defaults.
            if isinstance(DEFAULT_CONFIG[key], dict) and isinstance(value, dict):
                config[key] = {**DEFAULT_CONFIG[key], **value}
            else:
                config[key] = value
    apply_env_overrides(config)
    return config


def setup_logging(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    handlers: List[logging.Handler] = [logging.FileHandler(log_dir / "photo_selector.log")]
    # Only echo to the console when run interactively; under launchd stdout is
    # redirected to a log file and would duplicate every line.
    if sys.stdout.isatty():
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
        handlers=handlers,
    )


def to_bool(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"true", "yes", "1"}
    return bool(value)


class PhotoSelector:
    def __init__(self, config: dict, test_mode: bool = False):
        self.config = config
        self.test_mode = test_mode
        self.metadata_dir = Path(os.path.expanduser(config["metadata_dir"]))
        self.metadata_dir.mkdir(parents=True, exist_ok=True)
        self.history_file = self.metadata_dir / "printed_history.json"
        # sha256 -> capture time of every photo a completed run has considered.
        self.seen_file = self.metadata_dir / "seen_history.json"
        self.week_start, self.week_end = self.get_week_range()
        self.attempted = 0  # photos sent for rating in the last select_top_photos() call

    # ----- collecting -------------------------------------------------------

    @staticmethod
    def get_week_range(now: Optional[datetime] = None) -> Tuple[datetime, datetime]:
        """The 7 days up to now.

        Run every Friday at 3 PM this covers photos taken from last Friday 3 PM
        up to today 3 PM, so photos taken on Friday afternoon or evening count
        toward next week. A late run (the Mac was asleep) overlaps the next one a little;
        the print history keeps the same photo from being printed twice.
        """
        now = now or datetime.now()
        return now - timedelta(days=7), now

    def collect_weekly_photos(self, source, workdir: Path) -> List[Photo]:
        """Photos taken during the week (by EXIF date), plus late arrivals, with exact duplicates removed.

        A late arrival was taken in the `late_arrival_days` before the week but
        wasn't on the NAS (or in Amazon Photos) when the previous run looked, so
        no completed run has considered it. Until one run has finished there is
        nothing to compare against, so the first run looks at the week only.
        """
        logger.info(
            f"Selecting photos taken from {self.week_start:%Y-%m-%d %H:%M} to "
            f"{self.week_end:%Y-%m-%d %H:%M} in {source.name}"
        )
        late_days = self.config["late_arrival_days"]
        seen = self.load_seen() if late_days > 0 and self.seen_file.exists() else None
        if seen is None:
            photos = source.collect(self.week_start, self.week_end, workdir)
            logger.info(f"Found {len(photos)} unique photos taken in the past week")
            return photos

        earliest = self.week_start - timedelta(days=late_days)
        found = source.collect(earliest, self.week_end, workdir)
        this_week = [p for p in found if p.taken >= self.week_start]
        late = [p for p in found if p.taken < self.week_start and p.sha256 not in seen]
        logger.info(f"Found {len(this_week)} unique photos taken in the past week")
        if late:
            logger.info(
                f"Also including {len(late)} photos taken since {earliest:%Y-%m-%d %H:%M} "
                "that arrived after the last run"
            )
        return this_week + late

    def load_seen(self) -> Dict[str, datetime]:
        try:
            raw = json.loads(self.seen_file.read_text())
            return {sha: datetime.fromisoformat(taken) for sha, taken in raw.items()}
        except (OSError, ValueError, AttributeError) as e:
            logger.warning(f"Could not read {self.seen_file}: {e}")
            return {}

    def record_seen(self, photos: List[Photo]) -> None:
        """Remember the photos this run considered, so later runs don't count them as late arrivals.

        Entries too old to fall inside any future window are dropped to keep the file small.
        """
        seen = self.load_seen() if self.seen_file.exists() else {}
        seen.update({p.sha256: p.taken for p in photos})
        cutoff = self.week_start - timedelta(days=self.config["late_arrival_days"] + 7)
        data = {sha: taken.isoformat() for sha, taken in sorted(seen.items()) if taken >= cutoff}
        self.seen_file.write_text(json.dumps(data, indent=2))

    # ----- rating -----------------------------------------------------------

    def rate_photo(self, photo: Photo) -> Optional[Dict]:
        """Return a rating dict, or None if the photo couldn't be rated."""
        try:
            rating = rate_image(photo.path, self.config["family_photo_focus"])
        except Exception as e:  # unreadable file, or Vision failed on it
            logger.warning(f"Could not rate {photo.path.name}: {e}")
            return None

        if self.config["family_photo_focus"]:
            rating = self.apply_family_adjustments(rating)

        logger.info(f"Rated {photo.path.name}: {rating['score']}/10")
        return rating

    def apply_family_adjustments(self, rating: Dict) -> Dict:
        """Cap non-family photos and boost group/children photos, using the model's structured fields."""
        family_content = rating.get("family_content") or 5
        if family_content < self.config["min_family_score"]:
            rating["below_family_threshold"] = True
            rating["reasoning"] += f" (excluded: family content {family_content} < {self.config['min_family_score']})"
            return rating

        boost, reasons = 0, []
        try:
            people = int(float(rating.get("people_count", 0)))
        except (TypeError, ValueError):
            people = 0
        if self.config["prefer_multiple_people"] and people >= 2:
            boost += 1
            reasons.append(f"{people} people")
        if self.config["boost_children_photos"] and to_bool(rating.get("children_present")):
            boost += 1
            reasons.append("children present")

        if boost:
            rating["score"] = min(rating["score"] + boost, 10)
            rating["score_exact"] = min(rating["score_exact"] + boost, 10.0)
            rating["reasoning"] += f" (boosted +{boost} for: {', '.join(reasons)})"
        return rating

    # ----- selecting --------------------------------------------------------

    def load_printed_history(self) -> Dict[str, datetime]:
        """sha256 -> capture time of every photo printed so far."""
        if not self.history_file.exists():
            return {}
        try:
            raw = json.loads(self.history_file.read_text())
            return {sha: datetime.fromisoformat(taken) for sha, taken in raw.items()}
        except (OSError, ValueError, AttributeError) as e:
            logger.warning(f"Could not read {self.history_file}: {e}")
            return {}

    def record_printed(self, photos: List[Photo]) -> None:
        history = self.load_printed_history()
        history.update({p.sha256: p.taken for p in photos})
        data = {sha: taken.isoformat() for sha, taken in sorted(history.items())}
        self.history_file.write_text(json.dumps(data, indent=2))

    def select_top_photos(self, photos: List[Photo]) -> Tuple[List[Photo], int]:
        """Rate photos and pick the best, skipping bursts and past prints.

        Returns (selected photos, number successfully rated).
        """
        burst = timedelta(seconds=self.config["burst_window_seconds"])
        printed_times: List[datetime] = []
        if self.config["skip_previously_printed"]:
            printed = self.load_printed_history()
            printed_times = list(printed.values())
            before = len(photos)
            photos = [
                p for p in photos
                if p.sha256 not in printed and not any(abs(p.taken - t) <= burst for t in printed_times)
            ]
            if before != len(photos):
                logger.info(f"Skipping {before - len(photos)} photos already printed (or from the same burst)")
        self.attempted = len(photos)
        if not photos:
            logger.info("Nothing new to rate")
            return [], 0

        logger.info(f"Rating {len(photos)} photos with Apple Vision...")
        rated: List[Photo] = []
        for i, photo in enumerate(photos, 1):
            logger.info(f"Processing photo {i}/{len(photos)}: {photo.path.name}")
            rating = self.rate_photo(photo)
            if rating is not None:
                photo.rating = rating
                rated.append(photo)

        if not rated:
            logger.warning("No photos received valid ratings")
            return [], 0
        if len(rated) < len(photos):
            logger.warning(f"{len(photos) - len(rated)} photos could not be rated and were left out")

        eligible = [p for p in rated if not p.rating.get("below_family_threshold")]
        if len(eligible) < len(rated):
            logger.info(f"{len(rated) - len(eligible)} photos excluded for low family content")

        selected: List[Photo] = []
        # score_exact breaks ties between photos with the same rounded score.
        for photo in sorted(eligible, key=lambda p: p.rating.get("score_exact", p.score), reverse=True):
            if any(abs(photo.taken - s.taken) <= burst for s in selected):
                logger.debug(f"Skipping {photo.path.name}: same burst as a selected photo")
                continue
            selected.append(photo)
            if len(selected) == self.config["max_photos_to_select"]:
                break

        logger.info(f"Selected top {len(selected)} photos:")
        for i, photo in enumerate(selected, 1):
            logger.info(f"  {i}. {photo.origin} - Score: {photo.score}/10")
            logger.info(f"     Reasoning: {photo.rating.get('reasoning')}")
        return selected, len(rated)

    def save_selection_metadata(self, selected: List[Photo], found: int, rated: int) -> Path:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        summary_file = self.metadata_dir / f"selection_{timestamp}.json"
        summary = {
            "selection_date": timestamp,
            "week_range": f"{self.week_start:%Y-%m-%d %H:%M} to {self.week_end:%Y-%m-%d %H:%M}",
            "photo_source": self.config["photo_source"],
            "rated_with": "Apple Vision",
            "test_mode": self.test_mode,
            "total_photos_found": found,
            "total_photos_rated": rated,
            "selected_photos": [
                {
                    "rank": i,
                    "original_path": p.origin,
                    "filename": p.origin.rsplit("/", 1)[-1],
                    "taken": p.taken.isoformat(),
                    "sha256": p.sha256,
                    "rating": p.rating,
                }
                for i, p in enumerate(selected, 1)
            ],
        }
        summary_file.write_text(json.dumps(summary, indent=2))
        logger.info(f"Selection metadata saved to: {summary_file}")
        return summary_file

    # ----- printing ---------------------------------------------------------

    def printer_ready(self) -> bool:
        printer = self.config["printer_name"]
        status = subprocess.run(["lpstat", "-p", printer], capture_output=True, text=True)
        if status.returncode != 0:
            logger.error(f"Printer '{printer}' is not configured. Run setup_canon_printer.sh.")
            return False
        if "disabled" in status.stdout:
            logger.error(f"Printer '{printer}' is disabled: {status.stdout.strip()}")
            return False
        accepting = subprocess.run(["lpstat", "-a", printer], capture_output=True, text=True)
        if "not accepting" in accepting.stdout:
            logger.error(f"Printer '{printer}' is not accepting jobs: {accepting.stdout.strip()}")
            return False
        return True

    def lpr_command(self, file_path: Path, title: str) -> List[str]:
        cmd = ["lpr", "-P", self.config["printer_name"], "-T", title]
        for key, value in self.config["print_options"].items():
            if value is not None:
                cmd += ["-o", f"{key}={value}"]
        cmd.append(str(file_path))
        return cmd

    @staticmethod
    def pad_to_aspect(img: Image.Image, aspect: float) -> Image.Image:
        """Center the whole photo on a white page of long/short ratio `aspect`.

        A 4:3 photo on 4x6 paper gets about 1/3 inch of white at each end of its
        long side, and every print looks the same whichever way it's turned.
        """
        w, h = img.size
        long_side, short_side = max(w, h), min(w, h)
        if long_side / short_side < aspect:  # too square: lengthen the long side
            long_side = round(short_side * aspect)
        else:  # too long: widen the short side
            short_side = round(long_side / aspect)
        page_w, page_h = (long_side, short_side) if w >= h else (short_side, long_side)
        page = Image.new("RGB", (page_w, page_h), "white")
        page.paste(img, ((page_w - w) // 2, (page_h - h) // 2))
        return page

    @staticmethod
    def crop_to_aspect(img: Image.Image, aspect: float) -> Image.Image:
        """Center-crop to long/short side ratio `aspect`, keeping the photo's orientation.

        A 4:3 iPhone photo on 3:2 paper loses about 5% at each end of its long side.
        """
        w, h = img.size
        long_side, short_side = max(w, h), min(w, h)
        if long_side / short_side > aspect:  # too long: trim the long side
            long_side = round(short_side * aspect)
        else:  # too square: trim the short side
            short_side = round(long_side / aspect)
        new_w, new_h = (long_side, short_side) if w >= h else (short_side, long_side)
        left, top = (w - new_w) // 2, (h - new_h) // 2
        return img.crop((left, top, left + new_w, top + new_h))

    SRGB_PROFILE = ImageCms.createProfile("sRGB")

    @classmethod
    def to_srgb(cls, img: Image.Image, icc_profile: Optional[bytes]) -> Image.Image:
        """Convert from the photo's colour profile (Display P3 on iPhones) to sRGB.

        The G620 decodes JPEGs itself and only understands sRGB; it ignores
        embedded profiles, so P3 colours would otherwise print duller.
        """
        if icc_profile and img.mode in ("RGB", "CMYK"):
            try:
                source = ImageCms.ImageCmsProfile(io.BytesIO(icc_profile))
                return ImageCms.profileToProfile(
                    img, source, cls.SRGB_PROFILE,
                    renderingIntent=ImageCms.Intent.PERCEPTUAL, outputMode="RGB",
                )
            except (ImageCms.PyCMSError, OSError) as e:
                logger.warning(f"Could not convert colour profile, printing as-is: {e}")
        return img.convert("RGB") if img.mode != "RGB" else img

    def to_print_jpeg(self, source: Path, dest: Path) -> None:
        """Write a print-ready sRGB JPEG: upright, cropped to the paper's shape
        or padded with white to it (fit_to_paper), and resized to the printer's
        resolution (print_long_side_px).

        CUPS can't reliably handle HEIC, and EXIF orientation is often ignored.
        """
        with Image.open(source) as img:
            icc_profile = img.info.get("icc_profile")
            img = ImageOps.exif_transpose(img)
            img = self.to_srgb(img, icc_profile)
            fit, aspect = self.config["fit_to_paper"], self.config["paper_aspect"]
            if fit == "pad":
                img = self.pad_to_aspect(img, aspect)
            elif fit == "crop":
                img = self.crop_to_aspect(img, aspect)
            long_side = self.config["print_long_side_px"]
            if long_side and max(img.size) > long_side:
                scale = long_side / max(img.size)
                img = img.resize((round(img.width * scale), round(img.height * scale)), Image.Resampling.LANCZOS)
            # 4:4:4 keeps full colour detail; the default 4:2:0 halves it.
            img.save(dest, format="JPEG", quality=95, subsampling=0, icc_profile=ImageCms.ImageCmsProfile(self.SRGB_PROFILE).tobytes())

    def print_photos(self, photos: List[Photo]) -> List[Photo]:
        """Send photos to the printer. Returns the ones successfully queued."""
        printer = self.config["printer_name"]
        if self.test_mode:
            logger.info(f"TEST MODE: would print {len(photos)} photos on {printer}:")
            for i, photo in enumerate(photos, 1):
                logger.info(f"  {i}. {photo.origin}")
                logger.info(f"     {' '.join(self.lpr_command(Path('<converted>.jpg'), photo.path.name))}")
            return []

        if not self.printer_ready():
            logger.info(f"Nothing printed; selection metadata is in {self.metadata_dir}")
            return []

        queued: List[Photo] = []
        with tempfile.TemporaryDirectory(prefix="photo-print-") as tmp:
            for i, photo in enumerate(photos, 1):
                logger.info(f"Printing photo {i}/{len(photos)}: {photo.path.name}")
                try:
                    jpeg = Path(tmp) / f"{i:02d}_{photo.path.stem}.jpg"
                    self.to_print_jpeg(photo.path, jpeg)
                    result = subprocess.run(
                        self.lpr_command(jpeg, photo.path.name), capture_output=True, text=True
                    )
                except Exception as e:
                    logger.error(f"Error printing {photo.path}: {e}")
                    continue
                if result.returncode == 0:
                    logger.info(f"✓ Sent to printer: {photo.path.name}")
                    queued.append(photo)
                else:
                    logger.error(f"✗ Failed to print {photo.path}: {result.stderr.strip()}")
            # lpr copies the file into the spool before returning, so the temp
            # files can be removed once all jobs are submitted.

        logger.info(f"{len(queued)}/{len(photos)} print jobs submitted to {printer}")
        return queued

    # ----- main -------------------------------------------------------------

    def run(self) -> int:
        logger.info("Starting weekly photo selection and printing")
        try:
            check_available()
        except VisionError as e:
            logger.error(str(e))
            return 1

        source = make_source(self.config)
        # Amazon photos are downloaded here; it's removed once printing is done.
        # A NAS share mounted for this run is unmounted by close().
        with tempfile.TemporaryDirectory(prefix="photo-selector-") as workdir:
            try:
                photos = self.collect_weekly_photos(source, Path(workdir))
                code = self.select_and_print(photos)
                # Only a completed real run counts: after a failed or test run,
                # the next run still treats these photos as unseen.
                if code == 0 and not self.test_mode:
                    self.record_seen(photos)
                return code
            except PhotoSourceError as e:
                logger.error(str(e))
                return 1
            finally:
                source.close()

    def select_and_print(self, photos: List[Photo]) -> int:
        if not photos:
            logger.warning("No photos taken in the past week were found")
            return 0

        selected, rated = self.select_top_photos(photos)
        if not selected:
            logger.warning("No photos selected")
            # Only a failure if photos needed rating and none could be rated.
            return 1 if self.attempted and not rated else 0

        self.save_selection_metadata(selected, found=len(photos), rated=rated)
        queued = self.print_photos(selected)
        if queued:
            self.record_printed(queued)

        logger.info("Weekly photo selection completed")
        return 0 if self.test_mode or len(queued) == len(selected) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Weekly Photo Selector and Printer")
    parser.add_argument("--test", action="store_true", help="Select photos but don't print")
    parser.add_argument("--config", type=Path, default=CONFIG_PATH, help="Path to config.json")
    parser.add_argument("--source", choices=SOURCES,
                        help="Where to get photos: synology (Synology Photos on the NAS) or amazon "
                             "(Amazon Photos). Overrides photo_source and PHOTO_SELECTOR_SOURCE; default synology.")
    args = parser.parse_args()

    config = load_config(args.config)
    if args.source:
        config["photo_source"] = args.source
    if config["photo_source"] not in SOURCES:
        parser.error(f"photo_source (config.json or PHOTO_SELECTOR_SOURCE) must be one of {', '.join(SOURCES)}, not {config['photo_source']!r}")
    setup_logging(Path(os.path.expanduser(config["log_dir"])))
    started = time.monotonic()
    code = PhotoSelector(config, test_mode=args.test).run()
    logger.info(f"Finished in {time.monotonic() - started:.0f}s (exit code {code})")
    return code


if __name__ == "__main__":
    sys.exit(main())
