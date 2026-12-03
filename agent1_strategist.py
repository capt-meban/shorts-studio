import json
import os
import re
import time
from datetime import date, timedelta
from pathlib import Path
from dotenv import load_dotenv
from google import genai
from google.genai import types
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

load_dotenv()

SCOPES = [
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
    "https://www.googleapis.com/auth/youtube.upload",
]
CLIENT_SECRETS_FILE = "client_secret.json"
TOKEN_FILE = "token.json"
# Models are tried in order. gemini-2.5-flash is added last as a safe fallback.
FALLBACK_MODELS = [
    "gemini-3.8-flash",
    "gemini-3.5-flash",
    "gemini-3.5-flash-lite",
    "gemini-2.5-flash",
]

# Your locked recurring protagonist bible
CHARACTER_BIBLE = """
CHARACTER: A young man in his early 20s, short black hair, light brown skin, clean-shaven, athletic build. His face, skin tone and features are always the same ordinary modern look in every video. He is a visitor from the present day who stands among soldiers of the past. He wears modern clothes as his base: a navy-blue hooded jacket with thin gold lines along the edges and a small gold arch symbol on the sleeve, with the hood down and the collar clearly visible at his neck, dark modern trousers and modern sneakers. On top he wears only a few period pieces appropriate to the era.
""".strip()

# What the channel's own numbers showed (YouTube Studio, 2 Dec 2026). Edit this as you learn more.
CHANNEL_LEARNINGS = """
What the channel's own numbers show (YouTube Studio, 2 Dec 2026). Edit this as you learn more.
Shorts (views | stayed to watch | avg % viewed | likes):
- Viking Shield Wall (battle, 7 Nov): 1.5K views | 59.6% | n/a | 10 likes | +3 subscribers
- Egyptian Chariot Charge (battle, 10 Nov): 1.0K | 65.5% | 72% | 23 likes
- Holding the Wing of the First (odd small role, 28 Nov): 376 | 55.9% | 45% | 13 likes
- Building a Wall of Biscuit Boxes (odd small job, 29 Nov): 211 | 46.1% | 74% | 3 likes
- Gladiator in the Colosseum (30 Nov): 63 | 59.4% | 86% | 2 likes
- Strangers Reach Tenochtitlan (27 Nov): 41 | 47.7% | 66% | 3 likes
- Trapped on Cao Cao's burning ship (1 Dec, still new): 23 | 62.2% | not ready | 1 like
What this suggests (not proof, only 7 Shorts):
- Most of a Short's views arrive in its first 1-2 days, then the curve goes flat, so the first day decides everything.
- The two best Shorts so far are big, instantly visible action scenes (a charge, a shield wall). Keep action and battle moments in the mix, but do not make every Short the same type.
- Many viewers swipe away in the first seconds (stayed to watch 46-66%; target above 65%). Openings that start with a date or a place lose viewers.
- Likes are low and shares are ZERO on every Short, and few viewers subscribe. The ending must make people want to comment, and the story should feel worth sharing.
""".strip()


def get_youtube_clients():
    creds = None
    if Path(TOKEN_FILE).exists():
        creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(CLIENT_SECRETS_FILE, SCOPES)
            creds = flow.run_local_server(port=0)
        Path(TOKEN_FILE).write_text(creds.to_json(), encoding="utf-8")

    youtube = build("youtube", "v3", credentials=creds)
    yt_analytics = build("youtubeAnalytics", "v2", credentials=creds)
    return youtube, yt_analytics


def fetch_channel_snapshot(youtube, yt_analytics) -> dict:
    channel_resp = youtube.channels().list(part="snippet,statistics", mine=True).execute()
    items = channel_resp.get("items", [])
    if not items:
        raise RuntimeError("No YouTube channel found for this Google account.")

    channel = items[0]
    channel_id = channel["id"]
    stats = channel.get("statistics", {})

    # Window = last 120 days up to today, so it never goes stale.
    end_date = date.today()
    start_date = end_date - timedelta(days=120)

    analytics_resp = (
        yt_analytics.reports()
        .query(
            ids=f"channel=={channel_id}",
            startDate=start_date.isoformat(),
            endDate=end_date.isoformat(),
            metrics="views,estimatedMinutesWatched,averageViewDuration,averageViewPercentage",
            dimensions="video",
            sort="-views",
            maxResults=10,
        )
        .execute()
    )

    video_ids = [row[0] for row in analytics_resp.get("rows", [])]
    titles = {}
    if video_ids:
        videos_resp = (
            youtube.videos().list(part="snippet", id=",".join(video_ids)).execute()
        )
        for v in videos_resp.get("items", []):
            titles[v["id"]] = v["snippet"]["title"]

    top_videos = []
    for row in analytics_resp.get("rows", []):
        vid = row[0]
        top_videos.append(
            {
                "video_id": vid,
                "title": titles.get(vid, "Unknown Title"),
                "views": row[1],
                "watch_minutes": row[2],
                "avg_view_duration_sec": row[3],
                "avg_view_percentage": row[4],
            }
        )

    return {
        "channel_title": channel["snippet"]["title"],
        "subscribers": stats.get("subscriberCount", "hidden"),
        "total_views": stats.get("viewCount", "0"),
        "total_videos": stats.get("videoCount", "0"),
        "recent_top_videos": top_videos,
    }


# ---------------------------------------------------------------------------
# Anti-repeat history + idea picker
# ---------------------------------------------------------------------------

def get_past_topics() -> list[str]:
    """Read every projects/short_*/package.json and list what was already used."""
    past = []
    for p in sorted(Path("projects").glob("short_*/package.json")):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            title = d.get("youtube_metadata", {}).get("title", "")
            first = d["script_beats"][0]["narration"]
            idea = d.get("chosen_idea", {})
            place = " / ".join(
                str(idea[k]) for k in ("story_type", "era", "location", "role") if idea.get(k)
            )
            line = " — ".join(x for x in (title, place, first) if x)
            if line:
                past.append(line)
        except Exception:
            continue
    return past


def _call_model(client, prompt: str, label: str) -> str:
    """Try each model in FALLBACK_MODELS until one answers."""
    last_error = None
    for model_name in FALLBACK_MODELS:
        try:
            print(f"{label} using {model_name}...")
            response = client.models.generate_content(model=model_name, contents=prompt)
            return response.text.strip()
        except Exception as e:
            print(f"{model_name} busy/unavailable ({e}). Trying next model...")
            last_error = e
            time.sleep(2)
    raise RuntimeError(f"All models failed. Last error: {last_error}")


def _extract_json(raw_text: str, open_ch: str, close_ch: str):
    start = raw_text.index(open_ch)
    end = raw_text.rindex(close_ch) + 1
    return json.loads(raw_text[start:end])


def suggest_ideas(client, snapshot: dict, past_topics: list[str]) -> list[dict]:
    past_block = "\n".join(f"- {t}" for t in past_topics) or "- None yet."
    prompt = f"""
You are the story editor for a first-person history YouTube Shorts channel.
Format: "You're a [role]..." Length: 35-45 seconds.

Channel data:
{json.dumps(snapshot, indent=2)}

WHAT THE CHANNEL HAS LEARNED:
{CHANNEL_LEARNINGS}

ALREADY USED (never reuse the era, battle, location or hook angle):
{past_block}

NICHE (never change): real history, told as a first-person time-travel POV with our recurring hero. No fantasy, no fiction, no modern-day events, no other topics.

Suggest 3 NEW story ideas. Rules:
- Each is a real, well-documented event or period, and the three are in DIFFERENT eras and regions (spread across the whole of history: ancient, medieval, early modern, modern; all continents).
- The three must be 3 DIFFERENT story types, chosen from: "battle or siege", "turning-point moment" (a famous decision or event), "disaster or survival", "everyday life or an ordinary job in a famous era", "exploration, invention or discovery", "trial, escape or rescue", "ceremony or spectacle".
  At least ONE of the three must be a big, instantly visible action moment (a battle, charge, siege, escape), because that has worked best so far. The other two must be different types.
  Do not use the same story type more than twice in a row (look at the ALREADY USED list).
- Each role is specific and high-stakes: the viewer must instantly picture where they stand and what could go wrong.
- "first_line" is what the viewer HEARS first: the danger or the odd fact, 8 words or fewer, second person, present tense. NO date, NO year, NO place name in it.
  Good: "You're chained to a burning ship."  Bad: "It is 208 AD at Red Cliffs."
- "key_object" is one visible thing that makes the first_line obvious in the first shot (a chain, a wing, a box wall).
- "choice" is the two one-word options the viewer is asked to comment (for example ["CUT","JUMP"]).
Return ONLY a JSON list of 3 objects, no markdown:
[{{"story_type": "...", "era": "...", "location": "...", "role": "...", "first_line": "...", "key_object": "...", "choice": ["A","B"], "why_it_works": "one sentence linked to the channel data"}}]
"""
    last_error = None
    for _ in range(2):
        try:
            raw = _call_model(client, prompt, "Brainstorming ideas")
            ideas = _extract_json(raw, "[", "]")
            if isinstance(ideas, list) and ideas:
                return ideas[:3]
        except Exception as e:
            last_error = e
            print(f"Could not read ideas ({e}). Retrying...")
    raise RuntimeError(f"Could not get story ideas. Last error: {last_error}")


def pick_idea(client, snapshot: dict, past_topics: list[str]) -> dict:
    while True:
        ideas = suggest_ideas(client, snapshot, past_topics)
        print("\n=== STORY IDEAS ===")
        for i, idea in enumerate(ideas, 1):
            choice = idea.get("choice") or []
            print(f"\n[{i}] {idea.get('role', '?')} - {idea.get('location', '?')} ({idea.get('era', '?')})")
            print(f"    Story type: {idea.get('story_type', '?')}")
            print(f"    First line: {idea.get('first_line', idea.get('hook', ''))}")
            print(f"    First shot shows: {idea.get('key_object', '?')}")
            print(f"    Ending choice: {' or '.join(str(c) for c in choice) if choice else '?'}")
            print(f"    Why: {idea.get('why_it_works', '')}")
        answer = input(
            f"\nType 1-{len(ideas)} to pick, r for new ideas, or type your own idea: "
        ).strip()
        if answer.isdigit() and 1 <= int(answer) <= len(ideas):
            return ideas[int(answer) - 1]
        if answer and answer.lower() != "r":
            return {"custom_idea_from_creator": answer}


# ---------------------------------------------------------------------------
# Script + prompts for the chosen story
# ---------------------------------------------------------------------------

def _first_sentence(text: str) -> str:
    return re.split(r"(?<=[.!?])\s+", text.strip())[0]


def check_package(pkg: dict) -> list[str]:
    """Checks the script against the channel rules. Returns a list of problems (empty = good)."""
    problems = []
    beats = [str(b.get("narration", "")) for b in pkg["script_beats"]]

    first = _first_sentence(beats[0])
    n = len(first.split())
    if n > 10:
        problems.append(f"The first sentence has {n} words. It must be 8 words or fewer and state the danger or the odd fact.")
    if re.search(r"\b(1[0-9]{3}|20[0-9]{2})\b", first) or re.search(r"\b(AD|BC|BCE)\b", first):
        problems.append("The first sentence contains a date or year. Move every date to the 2nd or 3rd sentence.")

    total = sum(len(b.split()) for b in beats)
    if not 78 <= total <= 98:
        problems.append(f"The narration is {total} words. It must be 80-95 words in total.")

    if not re.search(r"comment\s+\w+\s+or\s+\w+", beats[-1], re.I):
        problems.append("The last beat must end with the exact call to action 'Comment X or Y.'")

    opts = pkg.get("choice_options")
    if not (isinstance(opts, list) and len(opts) == 2 and all(isinstance(o, str) and o.strip() for o in opts)):
        problems.append("choice_options must be a list of exactly two one-word strings.")

    hb = len(str(pkg.get("hook_banner_text", "")).split())
    if not 2 <= hb <= 6:
        problems.append("hook_banner_text must be 3-5 words.")
    return problems


def generate_package(client, snapshot: dict, chosen_idea: dict, past_topics: list[str]) -> dict:
    past_block = "\n".join(f"- {t}" for t in past_topics) or "- None yet."
    idea_block = json.dumps(chosen_idea, indent=2, ensure_ascii=False)

    prompt = f"""
You are a YouTube Shorts strategist and cinematic AI video director for a historical time-travel POV channel.
Analyze this channel's snapshot and diagnose why views stalled:
{json.dumps(snapshot, indent=2)}

WHAT THE CHANNEL HAS LEARNED:
{CHANNEL_LEARNINGS}

NICHE (never change): real history told as a first-person time-travel POV with our recurring hero. Nothing fictional, nothing modern.

STORY CHOSEN BY THE CREATOR (write the whole Short about exactly this):
{idea_block}

ANTI-REPEAT RULE: never reuse any era, battle, location or hook from this list:
{past_block}

OPENING AND ENDING RULES (the most important rules):
A. The FIRST sentence of Beat 1 is the danger or the odd fact, 8 words or fewer, second person, present tense. It must NOT contain a date, a year, "AD", "BC" or a place name. If the chosen idea has a "first_line", use it exactly.
   Good: "You're chained to a burning ship."   Bad: "It is 208 AD at Red Cliffs."
B. The date and place come in the 2nd or 3rd sentence of Beat 1, in a few words.
C. Use short, punchy sentences (about 12 words or fewer). Present tense. No filler.
D. hook_banner_text says the same thing as the first sentence in 3-5 UPPERCASE words.
E. The FIRST camera shot of video prompt 1 (the first 2-3 seconds, the medium shot) must clearly show the chosen idea's "key_object" in frame, so the opening line is visible, not only heard.
F. The last beat ends with the binary question, then the exact call to action "Comment X or Y." where X and Y are the two one-word choices (use the idea's "choice" if given). Return them in "choice_options".

CRITICAL RULES FOR VIDEO PROMPTS:
1. Every video prompt MUST be written for a **10-second** vertical 9:16 video clip and explicitly include "Vertical 9:16 video, 10 seconds."
2. Every prompt MUST include this exact recurring protagonist description:
{CHARACTER_BIBLE}
3. Structure EVERY single prompt into 5 clear labeled blocks:
   - Opening continuity line + "Use the uploaded image as the reference for the main character... Vertical 9:16 video, 10 seconds."
   - CHARACTER: (exact description above + 1-2 era-specific accessories)
   - SOLDIERS / CROWD: (specific uniforms, actions, atmosphere)
   - STYLE & SETTING: (lighting, exact year/location, textures, 9:16 vertical)
   - SCENE: (3 distinct camera cuts inside the 10 seconds: "Start with a medium shot...", "Cut to a wide shot...", "Cut to a close-up... Slow push-in... End with: No text, no subtitles, no watermark.")
4. The narration MUST be 80-95 words (36-42 seconds when spoken) in total, divided into 4 distinct beats that match the 4 video prompts.
5. Keep the history accurate. Use only details you are confident are real.

Return ONLY valid JSON (no markdown fences) with this exact schema:
{{
  "diagnosis": "3-5 bullet summary of channel retention findings.",
  "hook_banner_text": "3-5 WORD UPPERCASE ON-SCREEN HOOK FOR FIRST 3 SECONDS",
  "first_line": "the exact first sentence of Beat 1",
  "choice_options": ["X", "Y"],
  "script_beats": [
    {{"beat": 1, "narration": "Opening hook sentences (0-10s)"}},
    {{"beat": 2, "narration": "Escalation sentences (10-20s)"}},
    {{"beat": 3, "narration": "Crisis/turning point sentences (20-30s)"}},
    {{"beat": 4, "narration": "Final climax, binary question, then Comment X or Y. (30-40s)"}}
  ],
  "video_prompts": [
    "Full detailed 10-second prompt for Beat 1",
    "Full detailed 10-second prompt for Beat 2",
    "Full detailed 10-second prompt for Beat 3",
    "Full detailed 10-second prompt for Beat 4"
  ],
  "youtube_metadata": {{
    "title": "Punchy Short title under 70 chars",
    "description": "Short description with 3-5 relevant hashtags",
    "best_upload_window_ist": "Suggested posting time in IST"
  }}
}}
"""
    last_error = None
    extra = ""
    best = None
    for attempt in range(3):
        try:
            raw = _call_model(client, prompt + extra, "Writing script and prompts")
            package = _extract_json(raw, "{", "}")
            # Basic sanity check so Agent 2 never gets a broken package.
            assert len(package["script_beats"]) == 4
            assert len(package["video_prompts"]) == 4
            # Gemini sometimes returns a list where text is expected. Make it text.
            if isinstance(package.get("diagnosis"), list):
                package["diagnosis"] = "\n".join(f"- {x}" for x in package["diagnosis"])
            package["diagnosis"] = str(package.get("diagnosis", ""))
            for b in package["script_beats"]:
                if isinstance(b.get("narration"), list):
                    b["narration"] = " ".join(str(x) for x in b["narration"])
            package["chosen_idea"] = chosen_idea
            package["first_line"] = _first_sentence(package["script_beats"][0]["narration"])

            problems = check_package(package)
            best = package
            if not problems:
                return package
            print(f"Script broke {len(problems)} rule(s):")
            for pr in problems:
                print(f"  - {pr}")
            if attempt < 2:
                print("Asking Gemini to fix them...")
                extra = "\n\nYOUR LAST ANSWER BROKE THESE RULES. Rewrite the whole JSON and fix every one:\n" + "\n".join(f"- {pr}" for pr in problems)
        except Exception as e:
            last_error = e
            print(f"Package was incomplete ({e}). Retrying...")
    if best is not None:
        print("WARNING: using the best version Gemini gave, but read the script and fix the points above by hand.")
        return best
    raise RuntimeError(f"Could not build a valid package. Last error: {last_error}")


def get_next_project_dir() -> Path:
    base = Path("projects")
    base.mkdir(exist_ok=True)
    nums = []
    for p in base.glob("short_*"):
        parts = p.name.split("_")
        if len(parts) > 1 and parts[1].isdigit():
            nums.append(int(parts[1]))
    next_num = (max(nums) if nums else 0) + 1
    return base / f"short_{next_num:02d}"


def save_project(package: dict, out_dir: Path):
    (out_dir / "raw_clips").mkdir(parents=True, exist_ok=True)
    (out_dir / "diagnosis.txt").write_text(package["diagnosis"], encoding="utf-8")
    (out_dir / "package.json").write_text(
        json.dumps(package, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    full_script = " ".join(b["narration"] for b in package["script_beats"])
    (out_dir / "script.txt").write_text(full_script, encoding="utf-8")

    prompts_formatted = "\n\n" + ("=" * 60 + "\n\n").join(
        f"PROMPT {i+1} (Matches Beat {i+1}: \"{package['script_beats'][i]['narration']}\")\n\n{p}"
        for i, p in enumerate(package["video_prompts"])
    )
    (out_dir / "prompts.txt").write_text(prompts_formatted.strip(), encoding="utf-8")
    (out_dir / "metadata.json").write_text(
        json.dumps(package["youtube_metadata"], indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


def make_client():
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("GEMINI_API_KEY not found in .env file.")
    return genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(timeout=60000),  # 60 seconds, then try the next model
    )


def main():
    client = make_client()

    print("Logging in to YouTube...")
    youtube, yt_analytics = get_youtube_clients()
    print("Reading your channel analytics...")
    snapshot = fetch_channel_snapshot(youtube, yt_analytics)
    past_topics = get_past_topics()
    print(f"Found {len(past_topics)} earlier Short(s) to avoid repeating.")

    idea = pick_idea(client, snapshot, past_topics)
    package = generate_package(client, snapshot, idea, past_topics)
    project_dir = get_next_project_dir()
    save_project(package, project_dir)

    print(f"\nDone! Created new project folder: {project_dir}")
    print(f"Title: {package['youtube_metadata']['title']}")
    print(f"Hook banner: {package.get('hook_banner_text', '')}")
    print(f"First line (what viewers hear first): {package.get('first_line', '')}")
    print(f"Ending choice: {' or '.join(package.get('choice_options', []) or ['?'])}")


if __name__ == "__main__":
    main()