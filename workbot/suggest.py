"""Jira task-suggestion step.

When a user answers No, this replies in the notification's thread with a few
unassigned tasks that fit the user's role.

Flow:
  - An hourly job caches the org-wide unassigned pool (jira.fetch_candidates),
    so handling a No needs no live Jira call.
  - On a No, we put the user's projects first in that cache, let Codex shortlist
    the tasks that fit their role (SHORTLIST), offer a random PICK_COUNT of them,
    and post them as a threaded reply (priority emoji, linked key and title, no
    preview).

Everything degrades gracefully: any failure (Jira, Codex, Slack) just means no
suggestion reply - the notification itself still stands.
"""

import json
import logging
import os
import random
import re
import subprocess
import tempfile
import threading

from . import briefs, db, jira, messages

logger = logging.getLogger("workbot")

# Suggestions are on only when explicitly enabled AND Jira is configured.
# Default off: a fresh install won't call Codex/Jira until you opt in.
ENABLED = os.environ.get("WORKBOT_SUGGEST_ENABLED", "0") not in ("0", "", "false", "no")
CACHE_MAX = int(os.environ.get("WORKBOT_SUGGEST_CACHE_MAX", "2000"))    # org-wide fetch cap (cached hourly, so generous)
CODEX_INPUT_MAX = int(os.environ.get("WORKBOT_SUGGEST_INPUT_MAX", "200"))  # passed to Codex
CODEX_TIMEOUT = int(os.environ.get("WORKBOT_SUGGEST_TIMEOUT", "90"))
# How many tasks one suggestion (first pick or follow-up) offers. Always this
# many when the pool has them: role fits first, then a top-up (see _top_up).
PICK_COUNT = max(1, int(os.environ.get("WORKBOT_SUGGEST_COUNT", "10")))
# The Home tab's "Suggest tasks" button DMs a longer list: every role fit up to
# DM_MAX, topped up to at least PICK_COUNT when few fit. Each DM'd task carries
# a brief now, so the default is 10 to keep the DM readable.
DM_MAX = max(PICK_COUNT, int(os.environ.get("WORKBOT_SUGGEST_DM_MAX", "10")))
# How much of the thread we feed back to Codex on a follow-up (last N messages,
# trimmed to a char budget) - keeps each conversational reply bounded in tokens.
# Replies themselves are uncapped: the terse "idk, have a task" style naturally
# discourages long chats, and the bot never replies to itself (bot_id filtered).
FOLLOWUP_CONTEXT_MSGS = int(os.environ.get("WORKBOT_SUGGEST_CONTEXT_MSGS", "12"))
FOLLOWUP_CONTEXT_CHARS = int(os.environ.get("WORKBOT_SUGGEST_CONTEXT_CHARS", "2000"))
# Variety across Nos: Codex shortlists up to SHORTLIST best-fit tasks and we
# offer a random PICK_COUNT of them, so repeats are allowed but new tasks rotate
# in. This replaced a "skip recent offers" filter: for a frequent No-sayer it
# drained their projects' pool and pushed picks into unrelated projects (a
# Hetzner Infra ticket offered to a Backend user). Priorities in ALWAYS_PRIORITIES
# are always offered when shortlisted, so an urgent ticket keeps surfacing.
# At least DM_MAX, so the DM list can be filled from role fits alone.
SHORTLIST = max(PICK_COUNT * 2, DM_MAX)
ALWAYS_PRIORITIES = {p.strip() for p in os.environ.get("WORKBOT_SUGGEST_ALWAYS", "Highest,High").split(",") if p.strip()}

# Codex writes session rollouts (which carry the rate-limit snapshot behind
# `/status`) under here; we read the newest one to surface account usage.
CODEX_HOME = os.environ.get("CODEX_HOME", "/app/.codex-home")

PRIORITY_EMOJI = {"Highest": "🔴", "High": "🟠", "Medium": "🟡", "Low": "🟢", "Lowest": "🔵"}


def enabled():
    return ENABLED and jira.configured()


def refresh_candidates():
    """Hourly: cache the org-wide unassigned pool so No handling needs no Jira call."""
    if not enabled():
        return
    cands = jira.fetch_candidates(CACHE_MAX)
    if cands:
        db.meta_set("jira_candidates", json.dumps(cands))
        logger.info("Cached %d Jira candidate tasks", len(cands))


def _candidates_for(user):
    """The org-wide cached pool, capped. The user's selected projects are a soft
    preference (handled in the prompt), not a filter - but we move their project
    tasks to the front so they always survive the input cap."""
    cands = json.loads(db.meta_get("jira_candidates") or "[]")
    projects = {k for k in (user.get("jira_projects") or "").split(",") if k.strip()}
    if projects:
        preferred = [c for c in cands if c.get("project") in projects]
        others = [c for c in cands if c.get("project") not in projects]
        cands = preferred + others
    return cands[:CODEX_INPUT_MAX]


def _project_names():
    """Project key -> name from the cache the Settings dropdown uses, or {}."""
    try:
        return {p["key"]: p["name"] for p in json.loads(db.meta_get("jira_projects") or "[]")}
    except Exception:
        logger.exception("Could not read cached Jira project names")
        return {}


def _listing(candidates):
    """The candidate pool as one line per issue, for the model's <stdin>, as
    'KEY [priority, project name] summary'. The name matters: a bare key like HI
    hides that it is 'Hetzner Infra', and the model then gave an infra timeout
    ticket to a Backend user."""
    names = _project_names()
    lines = []
    for c in candidates:
        project = c["project"]
        if names.get(project):
            project = f"{project} {names[project]}"
        lines.append(f"{c['key']} [{c['priority']}, {project}] {c['summary']}")
    return "\n".join(lines)


def _pref_clause(projects):
    """A soft project-preference sentence, or '' when the user picked no projects."""
    if not projects:
        return ""
    return (
        f" They usually work on projects {', '.join(projects)}, so prefer tasks in those - "
        "but a strong role fit in another project is fine."
    )


def _call_tokens(stdout):
    """Total tokens for a run, from the `--json` turn.completed event (input +
    output), or 0 if it can't be read."""
    total = 0
    for line in (stdout or "").splitlines():
        if '"turn.completed"' not in line:
            continue
        try:
            u = json.loads(line).get("usage") or {}
            total = int(u.get("input_tokens") or 0) + int(u.get("output_tokens") or 0)
        except Exception:
            pass
    return total


def _latest_rate_limits():
    """The most recent rate-limit snapshot Codex recorded (the data behind
    `/status`), read from the newest session rollout, or None. Codex only writes
    it to the rollout - there's no `codex usage` subcommand - so this is the way."""
    sessions = os.path.join(CODEX_HOME, "sessions")
    newest, newest_mtime = None, -1.0
    for root, _dirs, files in os.walk(sessions):
        for name in files:
            if name.startswith("rollout-") and name.endswith(".jsonl"):
                p = os.path.join(root, name)
                try:
                    m = os.path.getmtime(p)
                except OSError:
                    continue
                if m > newest_mtime:
                    newest, newest_mtime = p, m
    if not newest:
        return None
    rl = None
    try:
        with open(newest) as f:
            for line in f:
                if '"token_count"' not in line:
                    continue
                payload = (json.loads(line).get("payload") or {})
                if payload.get("rate_limits"):
                    rl = payload["rate_limits"]  # keep the last one in the file
    except Exception:
        logger.exception("Could not read rate limits from %s", newest)
    return rl


def _record_usage(stdout, meter):
    """After a Codex run: refresh the cached rate-limit snapshot, and (for metered
    runs only) add this run's tokens to the current cycle's counter. The cycle is
    keyed to the weekly rate-limit window, so it rolls over when that resets."""
    rl = _latest_rate_limits()
    resets_at = None
    if rl:
        db.meta_set("codex_rate_limits", json.dumps(rl))
        resets_at = (rl.get("primary") or {}).get("resets_at")
    if meter:
        db.add_codex_tokens(_call_tokens(stdout), resets_at)


# Codex is used here as a plain text model: every prompt is text in, text out,
# and says not to use tools. Its default coding-agent setup adds ~14k tokens of
# system prompt, tool definitions and instruction blocks to every call; these
# switches drop what WorkBot never uses and cut a call to ~4.7k input tokens.
# Without the shell tool, text inside a Jira ticket also cannot get it to run
# commands. Checked against codex-cli 0.162.1: after a CLI upgrade, run one call
# with `--strict-config` added to these args, since a renamed key fails there.
CODEX_INSTRUCTIONS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "codex_instructions.md")
CODEX_LEAN = os.environ.get("WORKBOT_CODEX_LEAN", "1") not in ("0", "", "false", "no")
CODEX_LEAN_ARGS = [
    # Replace the coding-agent system prompt (~5k tokens) with a two-line one.
    "-c", f'model_instructions_file="{CODEX_INSTRUCTIONS}"',
    # Tools and their instructions: shell, images, browser, apps, plugins,
    # skills search, agents, goals, hooks, web search.
    *[a for f in ("shell_tool", "unified_exec", "view_image", "image_generation", "browser_use",
                  "computer_use", "apps", "plugins", "skill_search", "tool_suggest", "multi_agent",
                  "goals", "sleep_tool", "hooks") for a in ("--disable", f)],
    "-c", 'web_search="disabled"',
    # Instruction blocks about sandbox, working dir and plan mode.
    "-c", "include_permissions_instructions=false",
    "-c", "include_environment_context=false",
    "-c", "include_collaboration_mode_instructions=false",
]


def _codex_run(prompt, listing, meter=True, timeout=None):
    """Run one Codex turn with the candidate list on stdin; return its answer text
    (or '' on any failure). OPENAI_API_KEY is stripped from the child env so Codex
    authenticates with the org subscription, not a personal API key. Every run
    refreshes the usage snapshot; metered runs also count toward the token cycle
    (the hourly usage poll passes meter=False so polling doesn't inflate it)."""
    env = {k: v for k, v in os.environ.items() if k != "OPENAI_API_KEY"}
    out_path = None
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            out_path = f.name
        proc = subprocess.run(
            ["codex", "exec", "--skip-git-repo-check", "--json", "-o", out_path,
             *(CODEX_LEAN_ARGS if CODEX_LEAN else []), prompt],
            input=listing, cwd="/tmp", env=env, text=True,
            capture_output=True, timeout=timeout or CODEX_TIMEOUT,
        )
        try:
            _record_usage(proc.stdout, meter)
        except Exception:
            logger.exception("Could not record Codex usage")
        with open(out_path) as f:
            return f.read()
    except Exception:
        logger.exception("Codex run failed")
        return ""
    finally:
        if out_path:
            try:
                os.unlink(out_path)
            except OSError:
                pass


def refresh_usage():
    """Hourly: a tiny Codex query whose only purpose is to refresh the account's
    rate-limit snapshot (so the Home tab's usage stays current even when the bot
    makes no suggestions). Not metered - this poll shouldn't inflate the token
    cycle. No-ops unless suggestions are enabled."""
    if not enabled():
        return
    _codex_run("Reply with just: ok", "", meter=False)
    logger.info("Refreshed Codex usage snapshot")


def usage_summary():
    """Display-ready Codex metrics for the Home tab, or None when nothing is known
    yet: {tokens, percent, window_minutes, resets_at, plan, secondary?}."""
    tokens = db.meta_get("codex_tokens_cycle")
    raw = db.meta_get("codex_rate_limits")
    if tokens is None and not raw:
        return None
    out = {"tokens": int(tokens) if tokens is not None else None}
    if raw:
        try:
            rl = json.loads(raw)
            primary = rl.get("primary") or {}
            out.update({
                "percent": primary.get("used_percent"),
                "window_minutes": primary.get("window_minutes"),
                "resets_at": primary.get("resets_at"),
                "plan": rl.get("plan_type"),
            })
            secondary = rl.get("secondary")
            if secondary:
                out["secondary"] = {
                    "percent": secondary.get("used_percent"),
                    "window_minutes": secondary.get("window_minutes"),
                    "resets_at": secondary.get("resets_at"),
                }
        except Exception:
            logger.exception("Could not parse cached rate limits")
    return out


def _codex_pick(candidates, role, projects):
    """Initial suggestion: a shortlist of up to SHORTLIST best-fit issue keys for
    the role, best first; [] on failure. Projects are a soft preference, not a
    hard filter. The prompt forbids padding: when it demanded an exact count, the
    model filled the last slots with tasks from unrelated projects."""
    prompt = (
        f"A {role} team member needs a task.{_pref_clause(projects)} The <stdin> block lists "
        "candidate Jira issues, one per line as 'KEY [priority, project] summary'. List up to "
        f"{SHORTLIST} that fit a {role}, best fit first, balancing fit and priority. Pick Low or "
        "Lowest priority tasks only as a last resort, when nothing of higher priority fits the "
        "role. Fewer is fine: never pad the list with tasks that do not fit the role. Output ONLY "
        "the issue keys, comma-separated, nothing else. Use only the list; do not use any tools."
    )
    return re.findall(r"[A-Z][A-Z0-9]+-\d+", _codex_run(prompt, _listing(candidates)))[:SHORTLIST]


def _sample(shortlist, count=PICK_COUNT):
    """`count` tasks from the shortlist: every ALWAYS_PRIORITIES task, then a
    random draw from the rest, shown in shortlist order (best fit first)."""
    must = [c for c in shortlist if c.get("priority") in ALWAYS_PRIORITIES][:count]
    rest = [c for c in shortlist if c not in must]
    chosen = must + random.sample(rest, min(len(rest), count - len(must)))
    return [c for c in shortlist if c in chosen]


def _top_up(picks, pool, count=PICK_COUNT):
    """Fill `picks` up to `count` from `pool`, in pool order. The pool lists
    the user's own projects first, each part priority-ordered, so a short role
    shortlist is padded with their projects' tasks before anything unrelated.
    Padding is done here, not by the model: asked for a fixed count, the model
    padded with off-role tasks from other projects."""
    out = list(picks)
    have = {c["key"] for c in out}
    for c in pool:
        if len(out) >= count:
            break
        if c["key"] not in have:
            out.append(c)
            have.add(c["key"])
    return out


def _codex_followup(candidates, role, projects, convo, exclude):
    """Follow-up: the member replied in the thread after an earlier suggestion.
    This uses a conversational prompt (distinct from the one-shot initial pick):
    the model reads the thread and decides whether tasks are even warranted.
    Returns (reply_text, keys) - a short natural message plus up to PICK_COUNT new task
    keys, or ('', []) on failure so the caller can stay silent."""
    # JSON shape shown to the model, with one placeholder per wanted key.
    keys_example = ",".join(f'"KEY{i}"' for i in range(1, PICK_COUNT + 1))
    exclude_part = (
        f" You have already suggested {', '.join(exclude)}; never offer those again."
        if exclude else ""
    )
    prompt = (
        f"You are WorkBot, a warm, upbeat teammate with a light sense of humour, helping a "
        f"{role or 'team'} teammate pick an unassigned Jira task in a Slack thread. Talk like a "
        "friendly colleague, not a form: natural, relaxed, a little playful. Never sound stiff or "
        f"robotic.{_pref_clause(projects)}{exclude_part} The <stdin> block lists candidate issues, "
        "one per line as 'KEY [priority, project] summary'. Here is the thread so far, oldest "
        f"first:\n\"\"\"\n{convo}\n\"\"\"\n"
        "Respond to their LAST message:\n"
        f"- If they want different or more tasks, choose up to {PICK_COUNT} fresh ones that fit a "
        f"{role or 'team'} member (balance fit and priority; Low/Lowest only as a last resort; "
        "fewer only when not enough fit, never pad with tasks that do not fit) and add a "
        "cheerful one-line intro.\n"
        "- If they accept or pick a task, cheer them on and suggest NO tasks.\n"
        "- If the message is off-topic or silly, do NOT earnestly answer it: give a short, "
        "good-natured quip that plays along for a beat, then breezily steer back to tasks, and "
        "suggest NO tasks unless they asked for them.\n"
        "Reply with ONE line of JSON and nothing else: "
        '{"reply": "<your message to them, max 30 words>", "keys": [' + keys_example + ']}. '
        'Use "keys": [] when you are not suggesting tasks. Use only keys from the list. Do not '
        "use any tools."
    )
    answer = _codex_run(prompt, _listing(candidates))
    if not answer:
        return "", []
    # Pull the JSON object out of the answer, tolerating any stray text around it.
    data = {}
    try:
        m = re.search(r"\{.*\}", answer, re.DOTALL)
        if m:
            data = json.loads(m.group(0))
    except Exception:
        logger.exception("Could not parse follow-up JSON: %r", answer[:200])
    reply = (data.get("reply") or "").strip()
    keys = [k for k in (data.get("keys") or []) if isinstance(k, str)][:PICK_COUNT]
    # Last-ditch: JSON unusable but the model named some keys in prose - use them.
    if not reply and not keys:
        keys = re.findall(r"[A-Z][A-Z0-9]+-\d+", answer)[:PICK_COUNT]
    return reply, keys


def _pick(user, candidates, count=PICK_COUNT, minimum=None):
    """Initial pick: a random draw of up to `count` from Codex's role shortlist
    (+ project preference), topped up from the pool to `minimum` (default
    `count`) when few fit; else the top `minimum` by priority."""
    minimum = count if minimum is None else minimum
    by_key = {c["key"]: c for c in candidates}
    role = (user.get("role") or "").replace(",", "/")  # multi-role -> "Backend/DevOps"
    projects = sorted({k for k in (user.get("jira_projects") or "").split(",") if k.strip()})
    if ENABLED and role and len(candidates) > minimum:
        keys = _codex_pick(candidates, role, projects)
        # dict.fromkeys drops any key the model repeated, keeping order.
        shortlist = [by_key[k] for k in dict.fromkeys(keys) if k in by_key]
        if shortlist:
            return _top_up(_sample(shortlist, count), candidates, minimum)
    # Fallback: candidates are already priority-ordered.
    return candidates[:minimum]


def _escape(text):
    """Escape Slack's control characters. Jira titles are free text, and an
    unescaped '<!channel>' or '<@U...>' in one would ping people."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _pick_lines(picks):
    """Render picks one per line as: emoji [KEY] - Task title. Only the [KEY]
    part is the Jira link, so nothing in a title can break the link markup."""
    base = jira.BASE_URL
    lines = []
    for c in picks:
        emoji = PRIORITY_EMOJI.get(c.get("priority"), "⚪")
        line = f"{emoji} <{base}/browse/{c['key']}|[{c['key']}]>"
        # Titles are one line in Jira, but collapse any stray whitespace anyway.
        title = " ".join((c.get("summary") or "").split())
        if title:
            line += f" - {_escape(title)}"
        lines.append(line)
    return "\n".join(lines)


def _post(client, channel, thread_ts, text):
    """Post a threaded reply with link previews off (Jira links stay as labels)."""
    client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=text,
                            unfurl_links=False, unfurl_media=False)


def _post_picks(client, channel, thread_ts, picks):
    """Post a set of picks as a threaded reply (emoji + labeled link, no preview)."""
    _post(client, channel, thread_ts, messages.suggest_header() + "\n" + _pick_lines(picks))


def _reply(client, user_id, channel, thread_ts):
    user = db.get_user(user_id)
    if not user:
        return
    candidates = _candidates_for(user)
    if not candidates:
        return  # nothing in scope to suggest
    picks = _pick(user, candidates)
    if not picks:
        return
    try:
        _post_picks(client, channel, thread_ts, picks)
    except Exception:
        logger.exception("Could not post suggestions for %s", user_id)
        return
    # Remember the thread so the user can reply in it for a re-suggest.
    db.record_report_thread(channel, thread_ts, user_id, ",".join(c["key"] for c in picks))


def spawn(client, user_id, channel, thread_ts):
    """Run the suggestion + reply in the background (Codex takes a few seconds),
    so the No handler returns immediately."""
    if not enabled():
        return
    threading.Thread(target=_reply, args=(client, user_id, channel, thread_ts), daemon=True).start()


# Users with a "Suggest tasks" DM still being built, so a double click does
# not start a second Codex run.
_dm_inflight = set()
_dm_lock = threading.Lock()


def _brief_blocks(picks, found, lang):
    """The DM as Block Kit: a header, then per task a section (linked key, title
    and what it is) and a small context line with where it stands. Model text
    is escaped like titles, so it cannot ping anyone or break the markup."""
    base = jira.BASE_URL
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": messages.suggest_header(lang)}}]
    for c in picks:
        emoji = PRIORITY_EMOJI.get(c.get("priority"), "⚪")
        title = _escape(" ".join((c.get("summary") or "").split()))
        text = f"{emoji} <{base}/browse/{c['key']}|[{c['key']}]> - *{title}*"
        b = found.get(c["key"])
        if b and b["about"]:
            text += "\n" + _escape(b["about"])
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": text[:3000]}})
        if b and b["status"]:
            status = messages.suggest_status(_escape(b["status"]), lang)
            blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": status[:3000]}]})
    return blocks


def _dm_reply(client, user_id):
    """Build the 'Suggest tasks' list and DM it to the user who asked. Always
    answers (a 'none found' note if the pool is empty or the post fails to
    build), since the user is waiting on a button they just clicked.

    A 'looking...' note goes out first, because reading up on every task takes
    a while; the list is then posted as a new message (so it notifies) and the
    note is deleted. Tasks whose brief failed are listed without one."""
    channel = note_ts = None
    try:
        user = db.get_user(user_id)
        if not user:
            return
        lang = user.get("lang")
        channel = client.conversations_open(users=user_id)["channel"]["id"]
        if briefs.ENABLED:
            note_ts = client.chat_postMessage(channel=channel, text=messages.suggest_working(lang))["ts"]
        candidates = _candidates_for(user)
        picks = _pick(user, candidates, DM_MAX, PICK_COUNT) if candidates else []
        if not picks:
            client.chat_postMessage(channel=channel, text=messages.suggest_none(lang))
            return
        # The plain list doubles as the notification text and the fallback.
        text = messages.suggest_header(lang) + "\n" + _pick_lines(picks)
        found = {}
        try:
            found = briefs.build([c["key"] for c in picks], lang or messages.DEFAULT_LANG,
                                 lambda prompt, stdin, timeout: _codex_run(prompt, stdin, timeout=timeout))
        except Exception:
            logger.exception("Could not build task briefs for %s", user_id)
        if found:
            client.chat_postMessage(channel=channel, text=text, blocks=_brief_blocks(picks, found, lang),
                                    unfurl_links=False, unfurl_media=False)
        else:
            client.chat_postMessage(channel=channel, text=text, unfurl_links=False, unfurl_media=False)
    except Exception:
        logger.exception("Could not DM suggestions to %s", user_id)
    finally:
        if note_ts:
            try:
                client.chat_delete(channel=channel, ts=note_ts)
            except Exception:
                logger.exception("Could not delete the 'looking' note for %s", user_id)
        with _dm_lock:
            _dm_inflight.discard(user_id)


def spawn_dm(client, user_id):
    """Home tab 'Suggest tasks': DM the clicker a list in the background (Codex
    takes a few seconds). Ignored while a previous request is still running."""
    if not enabled():
        return
    with _dm_lock:
        if user_id in _dm_inflight:
            return
        _dm_inflight.add(user_id)
    threading.Thread(target=_dm_reply, args=(client, user_id), daemon=True).start()


def _thread_transcript(client, channel, thread_ts):
    """The thread as 'name: text' lines (last FOLLOWUP_CONTEXT_MSGS, trimmed to
    FOLLOWUP_CONTEXT_CHARS), so Codex sees the back-and-forth without ballooning
    the prompt. The bot's own lines are labelled 'WorkBot'."""
    resp = client.conversations_replies(
        channel=channel, ts=thread_ts, limit=max(FOLLOWUP_CONTEXT_MSGS, 20)
    )
    msgs = resp.get("messages", [])[-FOLLOWUP_CONTEXT_MSGS:]
    lines = []
    for m in msgs:
        who = "WorkBot" if m.get("bot_id") else (m.get("user") or "user")
        text = (m.get("text") or "").strip().replace("\n", " ")
        if text:
            lines.append(f"{who}: {text}")
    convo = "\n".join(lines)
    return convo[-FOLLOWUP_CONTEXT_CHARS:]


def _has_image(event):
    """True if the message carries an image/gif attachment - we don't engage with
    those (the model only reads text, so there'd be nothing to go on)."""
    return any(
        (f.get("mimetype") or "").startswith("image/") for f in (event.get("files") or [])
    )


def _followup(client, event):
    channel = event.get("channel")
    thread_ts = event.get("thread_ts")
    # Nothing to respond to: an image/gif post, or a message with no text.
    if _has_image(event) or not (event.get("text") or "").strip():
        return
    # Anyone in the thread may get a reply (no caps). Suggestions stay anchored to
    # the user the thread is about, so role/projects come from that user, not the
    # author. The bot never replies to itself (bot_id filtered in the handler).
    row = db.get_report_thread(channel, thread_ts)
    if not row:
        return  # not a thread we suggested in
    user = db.get_user(row["user_id"])
    if not user:
        return
    candidates = _candidates_for(user)
    if not candidates:
        return
    try:
        convo = _thread_transcript(client, channel, thread_ts)
    except Exception:
        logger.exception("Could not read thread %s", thread_ts)
        return
    role = (user.get("role") or "").replace(",", "/")
    projects = sorted({k for k in (user.get("jira_projects") or "").split(",") if k.strip()})
    already = [k for k in (row.get("suggested") or "").split(",") if k]
    # Conversational turn: a short reply, plus fresh task keys only if warranted.
    pool = [c for c in candidates if c["key"] not in set(already)]
    reply, keys = _codex_followup(pool, role, projects, convo, already)
    if not reply and not keys:
        return  # Codex failed / nothing to say - stay silent
    # Only keys from the pool, so nothing this thread already offered comes back.
    by_key = {c["key"]: c for c in pool}
    picks = [by_key[k] for k in dict.fromkeys(keys) if k in by_key][:PICK_COUNT]
    if picks:
        # They asked for tasks: always offer a full set, padded from the pool.
        picks = _top_up(picks, pool)
    text = reply or messages.suggest_header()
    if picks:
        text = f"{text}\n{_pick_lines(picks)}".strip()
    try:
        _post(client, channel, thread_ts, text)
    except Exception:
        logger.exception("Could not post follow-up for %s", row["user_id"])
        return
    if picks:
        db.add_thread_suggested(channel, thread_ts, [c["key"] for c in picks])


def spawn_followup(client, event):
    """Handle a reply in a report thread in the background (Codex takes a few
    seconds). No-ops unless suggestions are enabled; all gating lives in
    _followup, which ignores anything that isn't a tracked report thread."""
    if not enabled():
        return
    threading.Thread(target=_followup, args=(client, event), daemon=True).start()
