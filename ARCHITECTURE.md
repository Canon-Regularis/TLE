# Architecture

One process runs three parts: TLE, a Codeforces bot; KCPC, one club's features;
and an access layer that decides who may use each command, and where. All data
is in SQLite files.

| Section | Question |
| --- | --- |
| [1. Summary](#1-summary) | How is it built? |
| [2. Reasons](#2-reasons) | Why is it built so? |
| [3. Changing it](#3-changing-it) | How do I change it, and what can break? |
| [4. Open work](#4-open-work) | What can I pick up? |

[INSTALLATION.md](INSTALLATION.md) covers setup, and [README.md](README.md) the
features and settings.

## 1. Summary

### Parts

```mermaid
flowchart LR
  D["Discord"] <--> B["TLEBot"]
  B --> A["tle/access"]
  B --> T["tle/cogs"]
  B --> K["tle/kcpc"]
  T --> U["tle/util"]
  K -->|"Codeforces client, caches, events, handles"| U
  U <--> CF["Codeforces"]
  K <--> X["AtCoder, AtCoder Problems, Luma, icpc.global, clist.by"]
  A --> UD[("user.db")]
  U --> UD
  U --> CD[("cache.db")]
  K --> KD[("kcpc.db")]
```

| Place | Holds |
| --- | --- |
| `tle/__main__.py` | `TLEBot`: start and stop |
| `tle/extensions.py` | which extensions load (`DISABLED_EXTENSIONS`) |
| `tle/config.py`, `tle/constants.py` | settings; new ones go in `config.Settings` |
| `tle/cogs` | TLE's commands |
| `tle/util` | Codeforces client, caches, TLE's databases, tasks, events, OAuth |
| `tle/access` | the rule table, the check of every command, `/access`, `/help` |
| `tle/kcpc` | the club's features, in layers |
| `tests/unit`, `tests/component`, `tests/integration` | tests of TLE and access |
| `tests/kcpc` | tests of KCPC; `component/booting.py` boots the real bot |

### Layers of KCPC

An arrow means "imports".

```mermaid
flowchart BT
  bot["bot: Discord toolkit"] --> core["core: no Discord, no TLE"]
  platforms["platforms: site adapters, no Discord"] --> core
  features["features: one package each"] --> bot
  features --> platforms
  features --> core
  boot["services, bootstrap"] --> bot
  boot --> core
  boot -.->|"settings only"| features
```

`bot` and `platforms` don't import each other, and neither do features. In a
feature, only `cog.py` and `views.py` import Discord. Each layer has its own list
of allowed TLE modules, and nothing in KCPC imports `tle.access`.
`tests/kcpc/unit/test_architecture.py` enforces all this.

### Start and stop

`TLEBot.setup_hook` runs before the bot connects. Its order is fixed by
`test_setup_hook_starts_things_in_order`, which covers all but the OAuth server:

1. the `tle.logging` extension, so that start-up problems reach the log channel
2. the databases, caches and events (`codeforces_common.initialize`)
3. the access settings, `/access` and `/help`
4. KCPC's services (`bootstrap.build_services`)
5. the daily copies of `user.db` and `kcpc.db` (`kcpc/core/backups.py`)
6. TLE's extensions, then KCPC's
7. the OAuth server, if configured
8. the bot's owners, the report of commands without a rule, and the pass that
   hides staff slash commands
9. the slash command sync

A TLE extension that fails to load stops the bot. A KCPC extension that fails is
logged and left out; if KCPC's services fail, all of KCPC is. Three things in KCPC
can still stop the bot: an error in the `tle.kcpc.core` modules that `config.py`
and `__main__.py` import, an invalid `KCPC_TIMEZONE`, and a slash command that
Discord refuses.

`TLEBot.close` runs these steps, in order:

1. TLE's tasks (`tasks.stop_all`) and the presence task
2. the daily copies (up to 15 seconds for a copy in progress, which is never
   cancelled; one still running then ends with the process, and its `.partial` file
   never counts as a copy)
3. KCPC's services (up to 15 seconds): its jobs, its HTTP client (4 seconds), then
   `kcpc.db`, whose limits leave room for the last
4. the OAuth server: the server (3 seconds), then its HTTP session (1 second)
5. the Discord connection, which unloads the cogs
6. the Codeforces connection
7. `user.db`, then `cache.db`

Each step has a time limit, 5 seconds unless said otherwise (`tle/util/shutdown.py`).
A step that fails or runs out of time is logged, and the others still run. So the
close ends within a minute, inside the 70 seconds Docker gives the bot. If a step
failed, the process ends at once with code 1: a database left open would keep it
running. An error that ended the bot's run, such as a failed start, is logged
first. A second call, or discord.py's own exit, waits for the same close.
`;meta kill` ends the process even if the close fails or hangs. `--nodb` replaces
`user.db` with a stand-in, and turns KCPC off.

### A command

```mermaid
flowchart LR
  P["; command"] --> C["TLEContext"]
  S["slash command"] --> AT["AccessTree"] --> C
  C --> CH["AccessService.check"]
  CH -->|"allowed"| R["cooldown, then the cog"] --> SE["ctx.send"]
  CH -->|"refused"| E["bot_error_handler"]
```

`check` keeps its decision on the context. If a slash command must answer
privately, `TLEContext` makes every answer private.

### An automatic post

This is a workshop reminder. Contest reminders take the same path.

```mermaid
flowchart LR
  L["Luma"] -->|"workshops.sync"| DB[("kcpc.db")]
  DB -->|"kcpc.reminders"| PL["plan()"] --> CL["claim, commit"] --> SD["send"] --> CF["confirm"]
  SD -.->|"result unknown"| RE["kcpc.reconcile"]
```

Reading a site and posting meet only in the database, so a site that is down
doesn't stop reminders of what is already known. The weekly problem, the algorithm
of the month and contest results plan their own posts, but publish the same way.

`kcpc.reconcile` settles a post whose send may not have arrived. It looks for the
post in the channel, and resends it only if the search was possible: without View
Channel or Read Message History it can't search (without the latter, Discord returns
an empty history, not an error), so the post waits, with a warning once a day. It resends only while the feature is on, the post
hasn't expired, and the feature's resend check (`core/publishing.ResendChecks`)
agrees. A post is resent only as it would read now: a reminder whose occurrence
changed since (another revision), or whose text would now differ, is given up, as is
a weekly post that would read differently (its Difficulty line aside), results or a
reminder of a platform the server no longer follows, a workshop reminder of a server
left without a calendar, or an algorithm topic since replaced. A post that can't be
settled before it expires is given up as lost, even if settling it raised an error,
unless the error came once the post was found or sent again: it stays claimed for the
next run to find. `publish` sends nothing already expired.

### Codeforces data

`ContestCache` sends `ContestListRefresh`, which wakes the caches of rating changes
and ranklists, and the timers of `;remind`. New rating changes send
`RatingChangesUpdate`, which updates rank roles and starts KCPC's results posts.
The caches start in `setup_hook`, before the cogs load, and send what they find at
once, so the cogs listen from `cog_load`, and the Contests and Reminders cogs each read
the contest list as they load. A task that waits for an event (`Waiter.for_event`) has a queue
of its own from the moment it starts: an event sent while it runs is kept for its
next wait. Servers are known only once the bot is ready, so rating changes sent
before then are left to a catch-up that runs every 10 minutes from then on. It
handles each contest rated in the last 48 hours, and since rank updates were first
recorded, in each server that has not had it. A server that is unavailable, or whose
member list hasn't loaded, is left to a later run; one whose list still hasn't
loaded 30 minutes after this run of the bot first found it loading is updated with
the members known, with a warning.
A server's rank update is claimed in
`rank_update` before it starts (migration 7), so the listener and the catch-up never
both do it, and one cut short is never done twice.
Each server's rank roles are updated, and its rank changes posted, on their own: a
failure in one step or one server stops neither the other step nor another server.
Members are matched to Codeforces' accounts by the handle asked for, as Codeforces
answers a renamed account under its new handle; the new handle is then saved
(`rename_handle`, which refuses one another member of the server has), so that the
rank changes posted next match it. A server that posts rank changes without
updating rank roles looks up only its members missing from the rating changes,
before each post. Handles are compared without regard to case
everywhere. A member whose handle is gone, whose
rank has no role, or whom Discord refuses is logged at INFO and skipped, with one
warning for the server; a bug is logged with its traceback.

Each `;remind` reminder is a task of the Reminders cog, kept by its channel, role,
contests and time: a refresh keeps those still wanted, and never cancels one being
sent. One replaced after its time, as when a contest is added at its start, hands
over to the new one for that time, which tries at once: after the send in flight,
if any, and only if that failed. A late post gives the time left. Leaving a server
drops its reminders. A server's channel, role and the bot's permissions are checked
when its reminders are planned and again when each is sent. A deleted channel or
role stops them; a missing permission, or a role that can't be pinged, is warned of
once per server until it is fixed. A send that Discord may not have taken (5xx,
429, a timeout or a network error) is tried again, from 30 seconds to every 4 minutes,
until the contest starts, with the same nonce, so that Discord drops a repeat of
one it took in the last few minutes. Anything else that stops a reminder is one
warning with the server and the cause, and one server's problem stops no other's.
As each is sent, the cog asks KCPC whether its contest reminders post Codeforces
rounds in that server and can post in their channel (`reminds_of_codeforces`
in `tle/kcpc/features/contests/settings.py`, imported lazily): if they do, the
reminder isn't sent, which is logged at INFO rather than warned of. Asking at send time follows KCPC's settings and channel,
which change without telling the cog; a question that fails is logged, and the reminder sent.

The caches' lists of contests and problems are tuples that every reader shares,
so none can sort or change them for the others. The contest list waits at least a
minute between reloads, even around a contest's start, and an empty answer never
replaces the contests known; nor does a problem list with no problem of a known
contest replace the problems known. The problem list keeps problems only of the
contests known, so its first load waits for the contest list. It keeps one problem
per contest and index (migration 3 of `cache.db`): problems of one name in
different contests are different, but one set in contests that start together,
such as both divisions of a round, is one. Whether a member solved a problem is
still told by its name.

### Data

| File in `data/db` | Holds | Schema | Safe to delete |
| --- | --- | --- | --- |
| `user.db` | Codeforces handles, duels, gitgud, starboards, access settings | numbered migrations, with a backup before each upgrade | no |
| `cache.db` | Codeforces data | numbered migrations | yes, then refill it |
| `kcpc.db` | KCPC's settings, contests, workshops, AtCoder links, the record of posts | numbered migrations, with a backup before each upgrade | no |

`UserDbConn` (`tle/util/db/user_db_conn.py`) opens `user.db` and holds no SQL of its
own. Each feature's SQL is in a repository of its own in `tle/util/db/user`, which
`UserDbConn` holds: `access_settings`, `bot_roles`, `duels`, `gitgud`, `handles`
(members' handles and the Codeforces accounts cached for them), `rank_updates` (the
rank-up channel, automatic role updates and each server's claimed rank update),
`rated_vcs`, `referrals`, `reminders` (each server's `;remind` settings) and `starboard`,
reached as `bot.user_db.handles.<method>`.

Every day, `kcpc/core/backups.py` copies `user.db` and `kcpc.db` into a `backups` folder
next to each, `data/db/backups` by default. It keeps the 7 newest copies of each, and
the last copy of each of the 7 latest days. `python -m tle.restore` (`tle/restore.py`)
puts a copy back while the bot is stopped.

`user.db` refuses a second pending or ongoing duel, or ongoing rated virtual contest,
for one member: triggers check each new or changed row (migration 3). `create_duel`
turns the refusal into `DuelistBusyError`; `create_rated_vc` looks for busy members
first, so that a refusal writes nothing, and raises `RatedVcBusyError`.
`tests/component/test_query_plans.py` checks that the lookups it lists find their rows
by an index, and `extra/benchmark_db.py` times them on large files. The duel lookups
by status alone (recent, ongoing and official duels) still read the whole table; see
Traps.

Each duel stores when its challenge expires and who offered a draw (migration 4), so a
restart keeps both. When the duel cog loads, it expires the challenges whose time ran
out and times the others; their buttons are gone, but their commands work. Duel
ratings are shared by every server, so a duel command looks up everything that can be
missing, members, handles and the problem, before it writes, and shows someone who
isn't a member by the handle they linked in the server, else by their ID. Each gitgud
challenge and duel also stores the server it was given in and the handles it is
judged with (migration 8); `discord_common.elsewhere_refusal` says where it may be
acted on, asking Discord about a member missing from the bot's list of that server's
members, which may not have loaded yet, and `cf_common.submissions_following_renames`
follows a stored handle that Codeforces renamed.

A rated virtual contest's sign-up lives in the RatedVc cog's memory, one open per
server, so a restart drops it; a contest that has started is in `user.db`, and after a
restart its Leave button is gone, but `;ratedvc leave` works. Join holds
the member's place while it checks them, with one Codeforces request, so the limit of
25 holds while checks run. When the sign-up time has passed, a task stores the contest
for those who joined, leaving out anyone in another contest by then. A member who
leaves before its first standings is taken out; one who leaves after stays in it, with
when they left (migration 9), and the watcher counts only what they sent by then, so
the contest still rates them.

Each rated virtual contest keeps its standings message's ID and the state of its
results post in `user.db` (migration 5). The watcher edits that message on each tick,
and posts it again if it was deleted. A contest that everyone left before its first
standings ends without them (or deletes them, if a tick posted them meanwhile); one
that everyone left after ends at the next tick, which becomes its end. At the end it
shows the final standings, saves the ratings with the post state "not
started", then builds the parts from `user.db` and marks the post "started", keeping
the parts (as JSON) and the channel. It sends each part and marks the post "done".
Each part's footer names the contest and the part. A retry, on a later tick or after
a restart, sends the kept parts to the kept channel, only those it can't find among
the bot's messages there since 10 minutes before the end. So members who leave, or
handles that change, between attempts can't move a line from one part to another.
If it can't read the channel, it sends nothing and tries again later; if more than
1000 messages came since, it gives up with a warning rather than risk a double post.

The bot gives a role only through `discord_common.give_role`, which checks it first
(`grantable_problem`: not @everyone, managed, at or above the bot, staff, or with a
moderation permission); a test fails on any other `add_roles`. `bot_roles` chooses
which role: rank and ping roles are kept by ID per server (`bot_role`, migration 6),
first suggested by name, and the same choice serves linking, rank updates and the
rank mentions in posts. `link_handle` checks the role before it saves anything; once
the link is saved, a role Discord refuses only becomes `LinkResult.role_problem`,
which each of the three link paths reports.

### Background work

| | TLE: `tle/util/tasks.py` | KCPC: `core/scheduler.py` |
| --- | --- | --- |
| Runs on | a delay or an event | slots in the club's time zone |
| State | in memory | in memory; `weekly.post` and `algo.post` record their last slot |
| After downtime | some tasks catch up from the databases | a persistent job runs its latest missed slot, if not too late |
| After an error | a failed run waits for its next run; a failed wait is tried again after 1 minute, doubling to 30 | a handler retries within its grace; an unexpected error pauses the job a minute |
| Status | `;meta tasks` lists both, and the backups' jobs: next run, last run (for a job, its last slot done or given up, which a failed run leaves as it was), failures, last error. A backup copy that fails counts for its database, not its job | the same |

## 2. Reasons

### Stated in the code, tests, commits, issues or README

| Decision | Reason | Consequence |
| --- | --- | --- |
| `aiosqlite` | Blocking database calls stopped the event loop | All database methods are async |
| Every database is a `kcpc/core/db.py` `Database`: one lock, `transaction()` | Commands shared one connection, and one command's commit or rollback took in part of another's change (#18) | Each method of `user.db` and `cache.db` is atomic. A cog groups calls with `user_db.transaction()`, with no Discord or Codeforces call inside |
| KCPC can fail alone | A club feature must not take TLE down | TLE's cogs import KCPC only inside functions |
| One KCPC module reaches `user.db` | TLE attaches it to the bot, where import rules can't see it | `bot/codeforces_links.py` is the only bridge to Codeforces handles, and to the roles TLE gives for each rank (`tle.util.bot_roles`) |
| Posts go out at most once: claim, commit, send, confirm | Members must not get the same ping twice (#1) | A crash can lose a post. Every automatic post uses `services.publisher`, outside transactions |
| `synchronous = FULL` in `kcpc.db` | A claim must be on disk before its post is sent | One disk sync for each commit |
| `plan()` uses only the time, the occurrences and the record of posts | A run can stop anywhere, or repeat, without a double post | Reminder logic is tested without Discord |
| An injected `Clock` | Tests drive time instead of waiting | KCPC code never calls `datetime.now` or `asyncio.sleep` |
| One access check and one rule table | Every command must be checked (#3) | Commands carry no role check of their own. A slash command that wraps no `;` command is refused, as the check can't see it |
| `rules`, `settings`, `table` and `policy` don't import Discord | Each decision can be tested on its own | `service.py` and `context.py` connect them to Discord |
| Who is decided before where | A refusal must not tell a member about a command they may not use | `;` gives no answer at all |
| The bot owner isn't an admin, nor the reverse | Owner commands affect every server | A club contest command needs both |
| The bot leaves an unlisted server only as it joins | A mistake in `ALLOWED_GUILD_IDS` must not remove it from the club's server | In unlisted servers it is already in, it ignores commands and does no background work (#60) |
| Calls to Codeforces are spaced, retried, and reported once per outage | Short failures are normal, and each used to be posted | Tasks log Codeforces errors at INFO; the client warns when they last |
| `contest.standings` is an anonymous GET | Codeforces refuses any other form for a regular contest | Only official contestants are listed; `ranklist/virtual.py` scores the rest |
| KCPC fetches no codeforces.com page | Its `robots.txt` and bot check forbid it | Solutions link to the contest page, unless an admin sets a link |
| AtCoder results come from profiles | Standings are off limits to bots | Results have no places |
| The rating monitor saves, sends the event, then refreshes | A slow refresh was cancelled, and the event with it | Keep this order (`359a06d`) |
| KCPC serves one club | Its servers share contests and a time zone | Commands that change club contests are the bot owner's |
| Compose stops the bot with SIGINT | Python as PID 1 ignores SIGTERM | `TLEBot.close` runs on stop |
| Triggers keep a member to one active duel and one ongoing rated vc (#21) | A unique index can't: a member is the challenger in one duel and the challengee in another, and a vc's status is in another table | Only new or changed rows are checked, so a file that already breaks the rule keeps working |
| A copy of a database is made with SQLite's backup call, checked, then renamed (#20) | A copy of the file alone misses what is still in its `-wal` file, and a copy cut short must never count | A file named `<name>.<time>.bak` is whole. Restoring moves the old `-wal` aside, as SQLite would apply it to the restored file |
| Cogs listen from `cog_load`, rank updates catch up for 48 hours, and each server's is claimed first (#28) | The caches send their first events before `on_ready`, and a contest's rating changes are sent once | A rank update cut short is not done again: `/roleupdate now` finishes it. A server the bot joined after a contest was rated is passed over |
| `;remind` keeps its own timers, checked, kept by time and retried, rather than moving to KCPC's reminder engine (#29) | The move needs a contest source over TLE's cache, and every server's settings moved from `user.db` to KCPC's | No record of sends: a restart forgets them, and a timed-out send retried minutes later can post twice. "One reminder system" stays open |
| The bot closes in steps, each within a time limit (#31) | A close that stopped at its first failure left the bot connected, part of it closed, and `;meta kill` never exited | A step that fails or hangs costs at most its limit; the process then ends with code 1 |
| A task's wait that fails is tried again, and `stop()` waits for the task to end (#31) | A failed wait ended a task with no trace, and a monitor stopped and started again found itself still running | `;meta tasks` shows each task's failures and last error |
| KCPC's and the OAuth server's close have a limit for each part, inside their own; a task stops whatever its cleanup raises (#31) | KCPC's parts could use all of its 15 seconds, so a hang cut short closing `kcpc.db`; the OAuth session waited for the server; an error in a task's cleanup as it stopped swallowed the stop, so `stop()` never returned | Such an error is logged as the task having "failed as it stopped", and counts in `;meta tasks` |
| A post is resent only after a search that could find it, and only if its feature's check still wants it (#32) | An empty history was read as a post not sent, and a bot without Read Message History sees only empty histories, so posts went out twice; old text was resent for features turned off or events that had moved | A post that can't be checked waits until it expires, then counts as lost. `;algo reroll` waits until this month's post is checked. A grouped reminder with one changed occurrence is given up whole |
| A post is resent only as it would read now, and one past its expiry is given up whatever error settling it raised, unless its post may be in the channel (#32) | A changed title, link or length kept the revision, so the old text went out again; weekly posts were always resent; a reminder of a platform the server stopped following waited, and could still go out; an unexpected error kept even an expired post claimed for ever | Of a grouped reminder given up because one occurrence changed, only that one is reminded of again; given up because one is of a platform the server stopped following, none is. A workshop reminder of a server that switched calendar waits until it expires. A post found or sent again whose settling keeps failing stays claimed until it settles. A weekly solution whose post is in the ledger keeps its link: `/kcpc weekly solution` refuses while the post may not have arrived, and after it is settled counts it as posted |
| A listing that can't be read, but whose ID can, counts as listed and unchanged (#33) | Adapters dropped a contest or workshop with a garbled time, so three reads later it was announced as cancelled while its site still listed it; and a few malformed answers (a time out of range, a charset such as `base64`, deeply nested JSON) raised errors other than `ExternalServiceError`, which a sync doesn't record as a failed read | It is never moved, reinstated or added from such a listing: a cancelled one stays cancelled, and a new one waits until it can be read. The first unreadable listing of each ID warns in the log channel, once per process |
| KCPC's HTTP client limits what it accepts: a body per host, redirects to hosts with a policy over HTTPS at public addresses, names that resolve to public addresses, and a pause of the whole host after a 429 (#34) | aiohttp followed redirects anywhere, plain HTTP and the bot's own network included, with the first host's headers; it read a body of any size, and 65 KB of gzip could grow to 64 MiB; a 429 slowed only the call that got it | A new site needs a policy before a redirect may lead to it, and a body limit if it sends more than 2 MiB. During a pause of over a minute, requests to that site fail at once, unsent |
| The admin, moderator and trusted roles are chosen in each server, by ID; a name in `.env` counts only while exactly one role has it (#58) | Any role named after `TLE_ADMIN` made its members admins, so a member who could create roles could make themselves one, /access included | `.env` applies where no role is chosen. Choosing one needs Manage Server, not the admin role alone. A chosen role that can't be read gives the level to nobody, and while a server's settings are broken no role gives any, so only Manage Server can repair them. A row with staff roles is of version 2, so a bot from before them finds it broken rather than ignoring them. KCPC reads the choices through `discord_common`, as it may not import `tle.access` |
| Background work asks `discord_common.bot_works_in` for each server: the starboard, TLE's reminders, rank roles on joining and rank updates, KCPC's algo, weekly and results jobs, its account refresh and workshop calendar sync, and every KCPC post, in `DiscordPublisher.publish` and before a resend (#60) | An unlisted server kept getting reminders, rank roles, reposts and KCPC posts, and used Codeforces quota, and its admins couldn't turn any of it off, as their commands were refused | One function, which KCPC can import, as it may not import the access service. A KCPC post there is refused as if its feature were off, and a stuck one is given up. Settings are kept, so it all starts again if the server is listed and the bot restarts. Upkeep that posts nothing, such as handle status and removing the repost of a deleted message, carries on, and a rated virtual contest already running finishes, as nobody there could stop it. The rank update's catch-up counts only listed servers, or it would read a contest's rating changes again on every run |
| A Codeforces sign-in links nothing until the browser that signed in presses Link on a page naming the Discord account, by its username first, and the server, with a token in its form and in an HttpOnly, SameSite=Strict cookie (#59) | The callback linked whatever account signed in to the member who started it, so a member could forward their link and get someone else's account, and the Trusted role with it | Before the answer the member hears at most that the sign-in failed, never which account signed in, so a forwarder never learns who it was. Link also needs a box ticked that says that Discord account is theirs, and links only if the member still has no handle, checked in the same transaction as the write. The page works for 5 minutes after signing in. `;handle set` and KCPC's link forget a member's sign-ins. The cookie is Secure only when the redirect URI is https, and a proxy must pass `/confirm` on as well as `/callback` |
| `UserDbConn` holds a repository for each feature's SQL, in `tle/util/db/user`; cogs reach it as `bot.user_db.<repository>`, while `get_bot_roles`, `get_all_access_settings`, `get_rated_vc_channel` and the other methods that tle/access and `tle/util/bot_roles` call, and the `get_handle`, `get_user_id` and `get_handles_for_guild` that the KCPC bridge calls, stay on `UserDbConn`, passed on to theirs (#72) | One file of about 1950 lines held the SQL of every feature, so a change to one meant reading past all the others | A repository asks `UserDbConn` for the database on each use, so it is always the one connected now, even one set without `connect()` as `extra/benchmark_db.py` does, and is one object for the connection's life, so a test can patch its methods; it joins the caller's transaction; tle/access and `bot_roles` take any object with their methods (their fakes do), so they don't depend on TLE's bot or its repositories, and the KCPC bridge reaches `bot.user_db` without importing `tle.util.db`; every other caller goes through the repositories, so a test that patches a repository's method sees every call; under `--nodb`, `DummyUserDbConn` refuses a repository as it refuses everything else; method names stay as they were, so each moved call changed only its path; a repository's types (`UniqueConstraintFailed`, `Referral` and so on) live in its module, which `user_db_conn.py` imports, and are re-exported from there, so `db.UniqueConstraintFailed` and every import of them still work |
| A repository method that returned a row as `Any` returns it typed: a `NamedTuple` built by name from its query's columns, most with `_base.row_as`, a `cf.User` for a cached account, or a plain value for one column; fields the bot always fills are typed as filled, and `tests/component/test_user_rows.py` keeps `Any` out of what any method returns (#92) | Rows were the database's named tuples, typed `Any`, so a cog's `row.field`, a column renamed in a query or a missing `None` check showed only when a member ran the command | For a `NamedTuple` or `cf.User`, a column renamed or dropped in a query fails as the row is built, in a test that reads it, and for a `row_as` type an added one too; a field typed as filled relies on what the bot writes, as a NULL there passes unchecked as the row is read, apart from a duel's type, which `DuelType` refuses; the checks found six commands that failed when a linked handle's Codeforces account wasn't stored, which now ask Codeforces for it (`cf_common.linked_account`), and reminder settings kept with NULLs from before migration 11, read as gone |
| Every Discord ID in `user.db` is an `INTEGER`, since migration 11, which made again each of the 17 tables that held them as text, with a `CHECK` that keeps each one an integer; a row whose ID wasn't one is logged and left out, but one of `access_settings` stops the upgrade (#75) | Most tables kept IDs as text and some as integers, so `UserDbConn` turned them back and forth, joined duelists to handles with a `CAST`, and a caller that forgot `int()` compared text with Discord's integers and found nothing; nothing stopped text such as `'u1'` being stored | The rebuild keeps each table's columns in order, its keys, its named indexes and the triggers that refuse a second ongoing rated vc (dropped first, as they name both of its tables, and made again last), and the sequences of challenges and rated vcs; a key of one ID is now the table's rowid; an ID is one if it is an integer or its plain text (`'01'` and `' 1'` aren't, so no two rows become one), and the members of a rated vc left out go with it; leaving out a server's access settings would drop its limits without a word, so that row stops the bot until it is fixed, with migration 11 undone (those before it stay done) and the copy from before the upgrade; `get_rated_vc_results` sorts members by ID as numbers; `duel` kept its `INTEGER` columns as they were, without a `CHECK`, as it never held text, and `duelist`'s ID is its rowid |
| A gitgud challenge and a duel are judged with the handles and server stored when given, by solves of their exact problem sent once they began (#61) | A member with a second account linked in another server could claim points or win a duel with problems it solved long ago, and a same-named problem in another contest counted | They are acted on only in their own server while the member can act there (the bot works there and they are a member), then anywhere, so that none gets stuck; decline and withdraw work anywhere. A stored handle Codeforces no longer knows is followed to the account's new one. Those given before keep no server or handle, so are judged with the handle linked where they are claimed, but by the same time and problem rules. Ratings and points stay shared |
| `handle refer` refuses a referrer in purgatory and a bot, and allows 3 referrals in 24 hours to members who aren't moderators or admins; each is kept in `trust_referral` (migration 10), logged and posted in the staff channel; moderators have `;handle untrust` and `;handle referrals` (#64) | One trusted member, or one put in purgatory who kept the role, could make any number of accounts trusted, and only Discord's audit log said who referred whom | The count and the insert are one transaction (`claim_referral`), so two referrals at once can't both take the last place; the row is dropped if the role isn't given, so a failed referral doesn't count; the staff-channel post comes after the role is given and never fails the command |
| Choosing the rank-change channel (`roleupdate channel`) and turning rank roles on or off (`roleupdate auto`) are for admins; `;meta backup` and `;meta tasks` answer only in the staff channel; a command in `table.PRIVATE_ON_SLASH` answers privately on slash whatever it sends (#63) | A moderator could choose where rank changes went, while every other channel for automatic posts is an admin's choice; backups and tasks can show file paths and errors; `/link`, `/notify`, `/kcpc` and `/access` were private only because each callback asked to be | `table.SHARED_LIMITS` makes a limit on `roleupdate publish` hold for `roleupdate channel`, which split from it; a staff tree is hidden behind Manage Messages when any of its commands is a moderator's, so `/roleupdate` stays in moderators' slash lists |
| A member who leaves a rated virtual contest after its first standings is still rated, on what they sent before leaving (#62) | Leaving cost nothing at any time, so a member losing near the end could leave and never lose rating | Leaving before the first standings, within about 5 minutes of the start, stays free, for a member who joined by mistake; staff's `;_unregistervc` stays free at any time |
| A problem is one per contest and index, but solved by its name (#30) | Problems of one name in different contests are different, and the list kept only one of each name | A member who solved one problem of a name isn't offered another of it: never a solved problem, at the cost of a few unsolved ones |
| Marking who left skips a server that is unavailable or not chunked, and refuses to mark at least 10 handles, and more than half, inactive at once (#27) | A member list that only partly loaded makes members who are there look gone | `mark_active_members` reactivates and deactivates in one transaction; only `/_updatestatus force:true` passes the limit |
| Members can't give themselves a rank's role: `/notify … on`, `/remind on` and `/role give` refuse it, and `/kcpc role`, `;remind here` and `/access role duel\|vc` refuse to choose it; `/kcpc channel` refuses a channel the admin can't send in (#65) | A rank role is usually colour only, so it passed the pings-only check, and the rank update touches only members with a linked handle, so a self-given rank stayed; an admin could have the bot post, and ping, where they couldn't | One rule for every self-service role, `discord_common.pings_only_problem`, which KCPC shares (`detail` names TLE's role, the permission or the channel for admins only); `bot_roles.purpose_problem` flags the roles the rank update manages, the one chosen for each rank (read with `adopt=False`, so checking keeps nothing) and any role named after a rank, which it takes from linked members; KCPC reaches it through `codeforces_links`, the one KCPC module that may import `tle.util.bot_roles`; taking a role away is never refused for being a rank's |
| A command's Codeforces request that would wait more than 15 seconds for its turn is refused with `cf.CodeforcesBusyError`; `;vc` and the heaviest plots run once at a time in a server; `/handle unmagic` has a cooldown; a challenger waits 10 minutes to challenge again a member whose challenge was declined, withdrawn or expired (#66) | Every request waits in one queue, `cf_ratelimit`, a second apart, with no bound: a few members repeating `;vc` (one request for each of up to 25 handles) or `handle unmagic` held up everyone's commands and the rank updates for minutes, and challenge, withdraw, challenge again pinged a member every 20 seconds | A ContextVar holds the command's task, set by the bot's before-invoke hook; a task copies it, so the requests a command makes through `gather` count as its own, but only while the command's task runs, so work it starts outlives it as background work; work it starts but doesn't wait for (`tasks.Task`, event listeners, the rated VC sign-up, reminders, duel timers, KCPC's shared solved-problems fetch) calls `cf.calls_in_background` first, and the trusted role's check, which nothing would make again, waits within `cf.waiting_its_turn`, as do the staff's commands that go through many contests or members (`;cache`, `/roleupdate now`, `;handle unmagic_all`), which refused part way would leave the work half done or count contests as failed, and `/roleupdate publish`'s lookup of renamed handles once it has the rating changes, whose failure is only logged; the refusal is checked before a request takes its place, so it adds no wait, Codeforces isn't asked, so it is no outage, and the command's cooldown is given back; `get_visited_contests` asks one handle after another, so that `;vc` doesn't refuse itself; `discord_common.once_at_a_time_in_server` is discord.py's `max_concurrency` giving back only a place it gave, as the slash form of a hybrid command gives one back even when refused; the challenge wait is read from the duel table (`cancel_duel` keeps `finish_time`), so it survives a restart without new state |
| A member's argument is checked as it is read, and one a command can't use is answered with the reason: `cf_common.FilterError` for filters and `ParamParseError` for numbers the plots take (#67) | Bad input such as `r>=abc`, `;gimme ""` or a lone `!` raised `ValueError` or `IndexError`, which no cog answers: the bot's handler logged them with the traceback and the message, the logging cog posted that in the log channel, and any member could fill it | Numbers are read with `str.isdecimal`, as `isdigit` takes such as `²`, which `int()` refuses; an empty argument is skipped; a lone `!` names nobody before discord.py's lookup refuses the empty name; the bounds (a 4-digit rating filter, years from 1970, `phase_days=`, `b=`, `s=`, `/plot cfdistrib`'s count, `;teamrate`'s `*1000`) keep the dates, floats and SQLite integers worked out later in range; `;gimme` takes a rating as `;duel challenge` does, from one `cf_common.PROBLEM_RATINGS`; a `FilterError`, raised before Codeforces is asked, carries `costs_no_wait`, so `send_error_if` gives back the cooldown's use; `;plot speed +scatter` draws no points when filters leave none, `;teamrate` cuts its title to Discord's 256 characters; a tag, matched tag or country given twice counts once, so `;gimme`'s field, `;handle list`'s title and `;plot country`'s eight stay within their limits, and that title is cut at 1000 characters; `codeforces_api.user.info` refuses a handle of anything but letters, digits, `_`, `.` and `-`, as Codeforces splits handles at `;` and drops other characters, so it would answer for more users, fewer or others; `/handle remove` takes one member; a KCPC contest starts within 10 years, so its end and reminders stay within `datetime`; a starboard message ID past 2**63 - 1, more than Discord gives and SQLite holds, is refused, and a link's numbers have at most 20 digits, as `int()` refuses more than 4300; `;remind here` takes up to 30 days, as a time of hundreds of digits overflowed the float that schedules it; a member typed as `""` is answered by `bot_error_handler`, as discord.py's lookup asks Discord for an empty name and raises `ValueError` inside `ConversionError`; `parse_date` gives 1 January 1970 as 0 where Windows' `mktime` refuses its first hours east of UTC |
| What a command shows is sized to Discord's limits even where Codeforces data or stored settings make it long, and an answer with nothing to show says so (#87): `;plot visualrank` with no rating change in its view (no handle named in the contest, and every change more than 250 either way) says so and that naming a handle widens the view; standings pages (`standings.make_pages`) take as many rows as fit, up to 15, in 2,000 characters for `;ranklist`'s message text and 4,096 for a rated virtual contest's embeds, a page where one row with every problem won't fit leaves the problem columns out with a note, and cuts names to 40 characters if it still doesn't fit, each page measured with its own footer so that one that fit before is unchanged, and the rated standings' "The top N" counts the rows shown; `;remind here` takes at most 10 times and refuses one given twice, and stored times it would refuse now are left out when reminders are scheduled and listed, while `;remind settings` lists as many as fit its field and then how many more; `;handle unmagic_debug` asks once for a handle typed twice in any case and splits a long answer over embeds | Each failed with "unexpected error" and a traceback in the log channel: `visualrank` divided by its zero points, Discord refused a ranklist page of about 12 problems with long handles and a `;remind settings` field of hundreds of times, a time stored before #67 limited them overflowed the float that schedules it at every contest, and Codeforces may answer once for a handle asked for twice | `MESSAGE_LIMIT` in `discord_common` beside the embed limits; `StandingsPage` carries each page's row count; `;handle unmagic_debug tourist;Petr` was already refused by `cf.user.info` since #67, and a test now holds it |
| The data folder and the logs are private to the bot's account: `setup()` sets the umask to 077 and makes `constants.DATA_DIRS` 0700 and the log files 0600, and `Database.open` makes each database and its side files 0600 before connecting (an existing one keeps only its owner's read and write bits, so one made read-only stays so); the logs are in `data/logs`, on the volume (#68) | Under the usual umask 022 the databases, their -wal and -shm files and the logs were created readable by every account on the machine, so any of them could read every member's handles, and the log, with IDs and failed commands, was inside the container, lost each time it was recreated | The explicit modes as well as the umask, so tests and tools that never run `setup()`, and files made before the upgrade, are covered too; SQLite gives the side files it creates the database's mode; a mode that can't change, a file owned by another account say, is a warning and not a refusal, so an upgrade never stops a bot that ran, and `warn_of_public_data` repeats what stays open once the log channel listens; `PrivateTimedRotatingFileHandler` makes each new log file 0600, and a rotated one keeps its mode; it doesn't log from `_open`, which runs inside its own `emit` at a rollover; a log file setup() can't open, as when `data/` belongs to another account so `data/logs` can't be made, leaves the bot logging to the console, and `warn_of_public_data` says so; the log rotates at midnight UTC, as `when='D'` counts from the file's last write, so a bot restarted daily never rotated, and on the volume the file would only grow; `DATA_DIRS` is listed, no longer every name ending in `DIR`, which made the bot create the font folder too |
| A plot with nothing to plot answers with a message: `centile` while the bot has no Codeforces ratings stored (it says the owner's `;cache ratingchanges all` loads them), `speed` with no contest solve within the filters, `howgud` when none of the members plotted has solved a gitgud problem, and `rating +peak` when no contest set a new highest rating, a handle's first contest always counting as its first peak; the font of member names in plots falls back to matplotlib's default when the Noto CJK font is missing, and the bot warns of it once the log channel listens (#69) | `centile` divided by the number of stored ratings, so with none, as on a new or deleted cache.db, it failed as an unexpected error, and the others sent an empty plot; the howgud, duel and rated VC plots failed when they drew without the font, as on a bot run without Docker or in the GitHub test job, which doesn't install it | The empty checks come before anything is drawn, and `centile`'s before any handle is looked up or Codeforces asked; `howgud` still plots when any member has solved one, the others counted 0; a missing font is a warning and not a refusal, as names in other scripts are only shown as boxes; `setup_hook` imports `graph_common` itself, as nothing imported before `setup()` may make the font, whose size comes from seaborn's settings when it is made; `+peak` counted a first contest from 1500, so since 2020 a newcomer's first contest, from 0 to a few hundred, was never a peak; `speed +scatter` named the points of the first handle after the second, so each handle's line now carries its name and its points its colour; each of the eight `;plot` commands #69 names now has a test that draws it from small data and reads its labels, legend and lines from the figure as it is saved, so every `;plot` command is now drawn by some test |
| Plots are drawn in one worker thread of their own, `graph_common._PLOT_EXECUTOR`: a command gathers its data and checks it on the event loop, then hands a `draw(fig, ax)` to `gc.send_plot`, which renders it on a new `Figure` of its own, never pyplot's, and sends it. Codeforces answers over 64 KiB (`_THREAD_PARSE_BYTES`, as KCPC's HTTP client) are decoded, and each method's result built through `_query_api`'s `build`, in one thread call (`_read`), which hands back only the built result; `getUsersEffectiveRating` builds its dict in a thread (#70) | Every plot drew with pyplot on the event loop, so a big one (`centile`, `hist`, `country`'s swarm) stalled every command, button and reminder while it drew; decoding `user.ratedList`, `contest.list` or a standings answer, megabytes each, and building their tuples did the same | One thread, as pyplot's figure was shared, matplotlib doesn't promise to be thread-safe and seaborn's styles are global: two plots asked for at once are drawn one after the other, while the loop stays free; no plot imports pyplot, and every drawing call is on the `Axes` it is given (seaborn's with `ax=`), so `sns.axes_style`, which changed every plot's settings while it lasted, became `ax.tick_params(bottom=True)`; `__main__.setup()` still sets the style once at start-up; a small answer is decoded on the loop, where a thread would cost more than it saves; `json.loads` keeps the interpreter's lock for its whole call, so a large answer decoded by it alone, even in a thread, stalled the loop as before (a second for a 130 MB `user.ratedList`): in the thread it makes each object with `_object_of`, a Python function, where the thread lets the loop run, so it is still `json.loads`, with its results and errors, at up to twice the CPU; what still holds the loop for a moment is turning the bytes into text (about 0.1 s for 130 MB), freeing the decoded answer, which `_read` drops in the thread (about 0.06 s), the garbage collector's full passes while so much is made (under 0.1 s each), and, as before #70, freeing a large built result where it was used, such as `getUsersEffectiveRating`'s rated list (about 0.05 s); a body that isn't JSON by its type is still an answer "without JSON", and one too deeply nested for Python is now that too, where it raised; `build` runs only on a 200 with a result, and what it raises is raised once the outage tracker has counted the answer, with its frames' locals cleared where the answer was read, so the error keeps none of it |
| mypy checks all of `tle` with every error code: `pyproject.toml` turns none off for `tle.cogs` or `tle.util` (only `tle.__main__` keeps `override` and `method-assign` off), no module turns one off with a `# mypy:` comment (the databases' modules turned `no-any-return` off), and every `# type: ignore[code]` names its code and says why after it, as `tests/unit/test_typing_rules.py` checks (#71) | The cogs and util turned off ten and eight codes, and the bot's services were untyped: `TLEBot.user_db` was `Any`, `cf_cache` and `event_sys` weren't declared, and every cog took `commands.Bot`, so none of the cogs' calls to them was checked, and a renamed method, a wrong argument or a missing `None` check showed only when a member ran the command | `TLEBot.user_db`, `cf_cache` and `event_sys` are typed properties; before setup each raises `__main__.ServiceNotReady`, an `AttributeError`, so `getattr(bot, 'user_db', None)`, as the access cog and KCPC ask, still gives None, and a cog that asks so for `event_sys` listens only once it is set up, and deleting one, as a test's patch does when it is undone, makes it not set up again; `close()` reads `_user_db` and `_cf_cache`, either of which is None if it closes before setup; under `--nodb`, `DummyUserDbConn` is a `UserDbConn` to the type checker and still refuses every use; the TLE cogs take `TLEBot` and their commands `GuildContext` (`tle/util/context.py`), whose `guild` is a `Guild`, as the access check refuses every command outside a server; its `author` may still be a `User`, for a slash command run just after leaving, which `/handle refer`, `/role` and `/remind on`/`off`, as they read its roles, answer with `NOT_A_MEMBER_TEXT`; discord.py's `hybrid_command`, `hybrid_group` and a group's `command` can't be typed for mypy, which reads their callbacks as `Never`, so TLE's cogs use `tle/util/hybrid.py`'s `command`, `group` and `prefix_group` (for `commands.group`, whose subcommands' decorator is the same `command`), which give discord.py's own objects, while KCPC's and the access cogs keep discord.py's with an ignore each, so they don't depend on TLE's bot; the user database's rows are typed (#92, above), and the cache database's are typed as the tuples they are; `paginator` pages may be text alone, and `delete_after` is passed only when set, as discord.py's types take no None for it |
| The duel rules are pure functions in `tle/util/duel_rules.py`: choosing a challenge's rating, type and problem, when a duelist solved the problem, judging the result, the rating change, and the waits to challenge again, offer a draw or invalidate (#72) | `duel challenge` and `duel complete` mixed these rules with Discord, database and Codeforces calls, so they could be tested only through a fake bot, and some cases were tested nowhere: a submission being judged, both duelists solving it, a draw in the same second | The cog asks for what a rule needs and passes it in, with the clock and its constants, which stay in `duel.py` where its help quotes them and tests patch them (only the Elo constant moved, with `elo_delta`); the random source is passed as `random.randrange`, read through `duel.random` when the challenge is made, so a test that fixes `duel.random.randrange` still fixes the problem; `elo_delta` is imported back into `duel.py`; a stored winner is compared as an int, so a duel stored without one is replayed as a draw, as before; the problem filters run in the old order, as whether a problem is nonstandard is looked up in the contest cache, which raises for a contest it lacks; the module is in `tle/util`, as every `tle/cogs/*.py` must be a cog with a `setup` (`test_typing_rules.py`), and those not starting with `_` load as extensions |
| The data behind six plots is prepared by pure functions in `tle/util/plot_data.py`: which contests `extreme` marks and how, the days and bars of `hist`, the percentile curve, view and labels of `centile`, the minutes per rating of `speed`, the view of `visualrank`, and the countries and their order in `country` (#72) | These commands worked out what to draw in the middle of the command, between Codeforces calls and the drawing, so a window or margin that was off by one showed only in a drawn plot, and was tested only through a fake bot | The commands still ask Codeforces and the database, check what they get and draw; they pass the clock in (`hist_window`'s `today`), so a test needs no frozen time; the arithmetic is copied as it was, including the floor division that places a `centile` name and the 200 that `visualrank` shows at least; `visualrank`'s mark size stays in `graphs.py`, its plot refused when no rating change is in view (#87); the rank colours stay in `graphs.py`, as they come from Codeforces' ranks, and so does `_get_extremes`, which reads Codeforces' types and runs inside `_plot_extreme`; `graphs._plot_extreme` keeps its arguments, as tests replace it; drawing still happens in `graph_common`'s one thread |
| Rated virtual contests are a cog of their own, `RatedVc` in `tle/cogs/rated_vc.py`, and what they share with `;ranklist` is in `tle/util/standings.py`: the standings tables and pages, `get_contest` and `ContestCogError` (#72) | `tle/cogs/contests.py` held the contest list, reminders, the ranklist and every rated virtual contest command, view and task in one cog of 2600 lines, though rated virtual contests share no state with the rest | Commands, access rules, cooldowns and `/help` pages are unchanged: `COG_CATEGORY` files `RatedVc` under the Contests page; the shared code is in `tle/util`, as cogs don't import each other, and takes the bot as an argument where it needs one; the cog logs as `RatedVc`, after its class, as Contests, Handles and Starboard do; the watcher keeps its task name, `WatchRatedVCs`, and results posts keep their footer, by which a retry finds the parts posted before; `DISABLED_EXTENSIONS` switches `tle.contests` and `tle.rated_vc` off apart, so `tle.contests` alone no longer switches rated virtual contests off |
| Contest reminders are a cog of their own, `Reminders` in `tle/cogs/reminders.py`, and how a contest is shown, which `/clist`, `;ranklist` and reminders share, is in `tle/util/contest_format.py` (#72) | Once rated virtual contests moved out, `tle/cogs/contests.py` still held `;remind`'s scheduling, retries and checks, about 700 lines, beside the contest list and the ranklist, though the two share only the contest cache | Commands, access rules, cooldowns and `/help` pages are unchanged: `COG_CATEGORY` files `Reminders` under the Contests page; each cog reads the contest cache itself as it loads, and again on each `ContestListRefresh` through a listener of its own, rather than one reading the other's lists, so either works without the other; the cog logs as `Reminders`, after its class; `DISABLED_EXTENSIONS` switches `tle.reminders` off apart from `tle.contests`, so a bot that switched reminders off with `tle.contests` alone needs `tle.reminders` too |
| CI tests every Python that `requires-python` allows, 3.10 to 3.14 then (3.15 from #107, and from 3.11 since #109); `pytest --cov=tle` fails below `[tool.coverage.report] fail_under` in `pyproject.toml`, 97, master's total rounded down when it was set; and the Codecov upload, on 3.11, fails the job when it fails, with the token in the `CODECOV_TOKEN` secret (#80) | `requires-python` had no upper bound while CI tested 3.10 to 3.12, so the bot claimed Pythons whose packages and standard library no test had run; coverage could fall with no check; and until 31 December 2026 Codecov refused master's uploads for want of a token while the job stayed green | A new Python is added to the matrix and to `requires-python` together, as `tests/kcpc/unit/test_deploy.py` checks; 3.15 waited for pandas 3, as pandas 2 has no build for it and the tests crashed the interpreter with one built from source, until #107; coverage rounds the total to a whole percent, half to even, before comparing, so a run fails at 96.5% or below, and 3.14 counts fewer statements than older Pythons; a pull request from a fork gets no secrets, and the action then uploads without a token, which Codecov takes from a fork of a public repository; an outage at Codecov longer than its few retries fails the 3.11 leg, and the other legs still finish; two tests assumed Python 3.12 or older: one imported discord.py's payload types at run time, which need `typing_extensions`, which nothing installs from 3.13, and one expected JSON 30,000 levels deep to be too deep, which from 3.14 Python parses if the thread's stack holds it, as it measures the C stack rather than counting levels; for the same reason GitHub's runner, whose stack is larger, parses JSON 100,000 levels deep, so the tests that send JSON 10,000 or more levels deep take the `deep_json_overflows` fixture in `tests/conftest.py`, which makes `json.loads` overflow on it as a small stack would, except the one that checks such JSON parses or is refused without a crash |
| TLE allows pandas 3 (`pandas >= 2.0, < 4` in `pyproject.toml` then, and at least 3.0.6 on 3.15; one `pandas >= 3.0.6, < 4` since #109), and CI tests Python 3.15; `tle/cogs/graphs.py` no longer registers pandas' matplotlib date converter, so the date plots go through matplotlib's own (#107) | pandas 2 has no build for 3.15 and gets no more releases; the converter was registered in 2019 against a pandas 0.24 warning, though TLE plots no pandas objects, and it was where the tests crashed on 3.15 with pandas 2 built from source | pandas 3 needs Python 3.11, so 3.10 got pandas 2.3.3 and the plots were tested on both until 3.10 was dropped (#109); 3.0.6 is the first pandas with builds for 3.15; the two converters draw the date plots the same, with the same ticks and labels, checked by drawing each plot both ways on pandas 2 and 3; they differ on an empty date axis, which TLE doesn't draw, and on a span under five seconds, such as `;plot curve` run seconds after its only solve, where matplotlib puts a tick every half second, labelled with minutes, seconds and microseconds, and pandas put one each second, labelled with the time of day; seaborn's floor rose to 0.13, as 0.12 fails on pandas 3; 0.13.2 is still its latest release, and `;plot country`, the only plot that passes data through it, draws its bar and swarm plots on pandas 3 without warnings |
| Where KCPC's contest reminders post Codeforces rounds (the contests feature loaded, the server's settings on, with a channel, following `codeforces`, with a reminder time its policy keeps or start posts, and the publisher's `can_post` true for that channel), TLE's `;remind` steps back: each reminder asks KCPC as it is sent, and isn't sent if so; `;remind settings`, `;remind here` and `/remind on` say so (#73) | A server that set up both got two posts for each round. Moving every server into KCPC (the issue's option A) would lose behaviour servers rely on: KCPC's engine drops a reminder when a shorter one is due within 30 minutes ("60 30 10" posts only at 10), no command sets its reminder times, it has no filter for non-standard rounds and no finished list, it has one channel and role for every platform, and Codeforces reminders would stop whenever KCPC is off or fails, which #103 ruled out | Two reminder systems stay, so a fix to one may be needed in the other. A server that wants TLE's for Codeforces takes `codeforces` out of KCPC's platforms. KCPC may not read `user.db`, so TLE asks KCPC and not the other way round. If, when a TLE reminder is due, KCPC's channel is gone or the bot lacks a permission there, TLE sends it, though KCPC may have posted already or post once the channel works again before the start (it retries an undeliverable reminder until then); if asking fails, TLE sends too, two posts rather than none. KCPC breaking after TLE's last reminder for a round stepped back leaves the round without a post, as TLE asks only at its own times. "One reminder system" stays open, behind those gaps |
| The bot's missing channel permissions are found by one `missing_permissions(channel, member, names)`, and named by one `permission_names`, both in `tle/util/discord_common.py` (#73) | TLE's reminders, the starboard and KCPC's publisher each had a copy, naming them two ways ('A, B, C' or 'A, B and C') | Each caller keeps its own set of permissions. Names read 'A, B and C', in title case or, for those Discord names otherwise, from a map in `discord_common` ('Send Messages in Threads', 'Manage Server', 'Video'); Mention Everyone keeps its title case, as Discord's name for it would read as several in a list; KCPC's `missing-permissions: …` reason stays raw. The staff-channel check in `tle/cogs/handles.py` and `can_ping_role` stay apart |
| TLE needs Python 3.11 (`requires-python = ">= 3.11, < 3.16"`) and pandas 3 (`pandas >= 3.0.6, < 4`), and mypy checks for 3.11 (#109) | Python 3.10 reached its end of life on 1 October 2026; keeping it meant testing the plots on pandas 2 and 3, a second set of packages in `uv.lock`, and workarounds for it in the code and tests | `uv.lock` has no packages only for 3.10, though numpy and contourpy still have one version for 3.11 and another from 3.12, and typing-extensions stays for 3.11 and 3.12, which aiohttp, aiosignal, icalendar and pytest-asyncio need below 3.13; `tle/kcpc/platforms/clist.py` still turns a closing `Z` or `z` into `+00:00`, as `datetime.fromisoformat` reads a `Z` but not a lowercase `z`, and `tests/kcpc/unit/test_clist.py` pins the lowercase one; a timeout needs no name of its own among the errors `tle/kcpc/core/http.py` retries, as a `TimeoutError` is an `OSError`; `asyncio.TimeoutError` and `timezone.utc` stay elsewhere, as they are the same objects as `TimeoutError` and `datetime.UTC`, and the `(str, Enum)` classes stay, as `StrEnum` would change what `str()` and f-strings give for a member |

### Inferred

No source states these reasons.

- **Features never import each other:** each works while another is off or broken.
  They share through registries in `core`, and copy some small helpers.
- **Access fails closed:** a missing rule or unreadable settings must not open
  anything. `/access` and `/help` keep working, so that an admin can repair it.
- **KCPC is a separate package and database:** fewer conflicts with upstream TLE,
  migrations and durability settings of its own.
- **Raw SQL:** small queries, with bound parameters.
- **Tokens to link accounts:** they need no OAuth, and AtCoder has no profile API.
- **Global slash sync:** one command list for all servers.

### Decision: two schedulers, one status view (#103)

**Context.** Background work runs on two frameworks of about the same size.
TLE's `tle/util/tasks.py` runs 11 tasks: the Codeforces caches, the handle
status and rank update catch-up, the rated vc watcher and the presence. KCPC's
`core/scheduler.py` runs 12 jobs (16 with clist credentials), and the backups
run their 2 on a scheduler of their own. They differ as the table in §1 says.
Each had its own status command and its own copy of the error text a status
keeps.

**Options.**

- A. KCPC's scheduler runs everything. Its core would need a job that a caller
  can wake (core may not import TLE's events), a delay counted from the end of
  each run (`Every` is a fixed grid, so the 6-hour problem cache started at
  05:59 would reload again at 06:00, and the contest cache picks its delay
  after each run), a ready gate for each job (the caches run before Discord is
  ready, KCPC's jobs after), and a scheduler TLE owns, since KCPC's doesn't
  exist under `--nodb`, with KCPC disabled or when it fails to start. All 11
  tasks and their tests would be rewritten.
- B. TLE's tasks run everything. KCPC's core may not import `tasks.py`, which
  imports discord.py and `codeforces_common`, and TLE's tasks would have to
  gain slots, recorded state, catch-up and retries within a grace: most of
  `scheduler.py` again.
- C. Keep both, and share what they have in common.

**Decision: C.** TLE's tasks wait for events and for delays counted from the
end of each run, and must run with KCPC off. KCPC's jobs run at slots in the
club's time zone, and two of them record their last slot and catch up. New
TLE work that waits for an event or a delay uses `tasks.py`; work at slots, or
that must catch up after downtime, uses the scheduler.

**Consequences.**

- One `describe_error`, in `tle/kcpc/core/errors.py`, which both may import.
  The scheduler and TLE's tasks cut it to 500 characters; the backups and the
  HTTP client keep it whole.
- `;meta tasks` is the one status view: TLE's tasks, the backups' jobs, and
  KCPC's jobs while KCPC runs, with their last errors. It works with KCPC off.
  The backups keep counting a failed copy for its database (a warning, and
  late on `/kcpc status`), not as a failure of their copy job.
  KCPC's job errors used to be shown only on the owner's `/kcpc status`, which
  answers privately; they now show where TLE's already did: only the owner can
  ask, and the answer goes to the staff channel, which every member who reads
  it sees. `/kcpc status` points to it for a release.
- Shutdown keeps three stop steps: TLE's tasks, the backups, KCPC.
- Revisit if KCPC's core gains a wake and a delay counted from each run's end.

### Accepted limits

- One process: caches, locks and pending sign-ins are in memory.
- English only. Tests compare texts exactly.
- icpc.global gives only dates, so the bot owner sets the times of ICPC contests.
- Two AtCoder contests that end together can be confused in the results.

## 3. Changing it

### Recipes

**TLE command.** Write it in a cog, without a role check, with `ctx: GuildContext`;
the cog takes the bot as `TLEBot`. Declare a command with a slash form with
`hybrid.command` or `hybrid.group` (`tle/util/hybrid.py`), and a `;` one with
`commands.command` or, for a group, `hybrid.prefix_group`: discord.py's hybrid
decorators and a group's `command` would each need an ignore. Add its rule to `RULES` in
`tle/access/table.py`: without one, it is the bot owner's alone, in the staff channel.
Update `test_access_table.py`, `test_command_catalog.py` and, for a slash form,
`test_slash_menu.py`. A new cog also needs a `COG_CATEGORY`. Put a rule that needs no
Discord, database or Codeforces in a module of pure functions in `tle/util`, as
`duel_rules.py` or `plot_data.py`, which the cog passes what it asked for, the clock
and any random source, and test it in `tests/unit`: every `tle/cogs/*.py` must be a
cog with a `setup`.

**KCPC feature.** `tle/kcpc/features/algo` is the model.

1. Create the package. Put SQL in `repo.py`, and Discord in `cog.py` and `views.py`.
2. Add it to `KCPC_EXTENSIONS`, after `kcpc.admin`.
3. For settings, register a `FeatureSpec` (`core/settings.py`). If it has a settings
   class, register it in `bootstrap._assemble`.
4. In `cog_load`, add jobs last, and undo earlier steps on an error: discord.py
   doesn't call `cog_unload` then.
5. Put `kcpc_admin_only()` on each admin command, and add the rules.
6. For automatic posts, register a resend check in `services.resend_checks` for its
   feature and key prefix, before the steps undone on an error, and unregister it in
   `cog_unload`. Without one, a post whose send may not have arrived is never resent.
   `always_resend` suits a post that nothing can make out of date; otherwise compare
   the stored message with the post as it would read now, as `WeeklyService.check_resend`
   does. A reminder source needs none: `ReminderEngine.register` adds checks that ask
   its `unfollowed` and `current_occurrence`, and compare the revision and the render.
7. Update `test_extensions.py`, `test_boot.py`, `test_feature_texts.py` and the tests
   of a TLE command.

**Contest site.** On clist.by, add a `ClistSource` to `clist_sources`. Otherwise write
an adapter in `platforms`, and a source in `features/contests/sources.py`, and give its
host a policy in `DEFAULT_POLICIES` (`core/http.py`), with a `max_body_bytes` if its
answers can pass 2 MiB. Then add it to `PLATFORMS`, `_PLATFORM_NAMES` and
`_SYNC_INTERVALS`. Problems or results from a new
site also need a migration, as the tables allow only `codeforces` and `atcoder`.

**Code for `user.db`.** Put a feature's queries in its repository in `tle/util/db/user`,
or in a new one, held by `UserDbConn`, for a new feature, and call them as
`bot.user_db.<repository>.<method>`; `UserDbConn` holds no SQL of its own. A
repository's types and errors go in its module, imported back into `user_db_conn.py` as
`X as X` so that `db.X` finds them; a repository never imports `user_db_conn.py`. A
method never returns a row as `Any`: a new one returns a `NamedTuple` in its module,
built by name with `row_as` from `_base.py`, or a plain value for one column.
`tests/component/test_user_rows.py` reads each row typed in #92 from a real query, and
checks that no repository method returns `Any`.

**Migration of a database.** For `kcpc.db`, add a module to `core/migrations` and list
it in `ALL_MIGRATIONS`; for `user.db` or `cache.db`, add a `Migration` to
`tle/util/db/user_migrations.py` or `cache_migrations.py`. One `db.execute` for each
statement. Never edit a released one, nor the messages its triggers abort with
(`user_migrations.DUEL_BUSY`), which the code looks for. A Discord ID in `user.db` is
an `INTEGER` column with `CHECK (typeof(column) = 'integer')`, or `IN ('integer',
'null')` where it may be NULL. Update `test_migrations.py` or
`test_db_migrations.py`, and `test_query_plans.py` for a new lookup. A database newer
than the code stops the bot, naming the file and both versions.

**Algorithm topic.** Add an `AlgoTopic` inside its level's group in `algo/catalog.py`.
Not first or last: `test_algo_cog.py` pins the first two and the last.

### Traps

- **Stored settings keep every field.** A new default, such as another contest
  platform, doesn't reach servers that have already changed that feature's settings.
- **Job names, delivery keys and topic slugs are stored.** Don't rename them.
- **A delivery key's prefix finds its resend check.** The part before the first `:`
  (`remind`, `notice`, `results`, `algo`, `weekly`) and the feature choose the check;
  a key with a new prefix waits until it expires unless a check is registered for it.
- **A reminder revision means one start, one state and one text.** A source bumps it
  whenever anything its posts show changes. If it uses one again, the new post counts
  as already made, and a post given up as changed is never made again.
- **A resend is compared with the post as it would read now.** A deploy that changes
  how a reminder or weekly post reads gives up the posts left unconfirmed across it,
  each with a warning that it "would now read differently".
- **An adapter must report every ID it lists but can't read** (its `unreadable`), and
  catch whatever reading one entry raises. An entry it drops silently counts as
  missing, and three missing reads announce it as cancelled.
- **A host's policy also says where redirects may lead and how much it may send.**
  KCPC's HTTP client follows a redirect only to a host in `DEFAULT_POLICIES`, and
  gives every other host 2 MiB. `local` lets a policy's host use plain HTTP and
  private addresses: it is for test servers only.
- **DNS that answers with private addresses blocks every KCPC fetch.** A name that
  resolves to one, as some VPNs, split-horizon DNS and filters that answer `0.0.0.0`
  make them, fails with "is at an address the bot doesn't connect to", which the log
  channel shows with the addresses.
- **Event waits are one-shot.** An event sent while its task is running is missed.
- **`tasks`, `codeforces_common` and `cache` import each other.** Import `tasks`
  lazily in `discord_common`.
- **Give a role only with `discord_common.give_role`**, and choose rank and ping
  roles with `bot_roles`, never by name: `tests/unit/test_role_grants.py` fails on
  any other `add_roles`.
- **A button must call `discord_common.button_allowed`** with its command's
  qualified name, which needs an access rule. No test enforces it.
- **`allowed_mentions` blocks role and @everyone pings** unless a message allows them.
- **No duel index starts with `status`.** Without statistics, SQLite would pick it for
  a member's duels and read most of the table. A query matches the expression index
  on handles only as `UPPER(handle)`, and the index of pending duels only when the
  status asked for is 0. The index of rated vcs whose results aren't posted serves
  only `results_post < 2`, written as is, and with no `ORDER BY id`.

discord.py:

- A `;` twin declared inside a group with a slash fallback of the same name removes
  that fallback. Add the twin in `cog_load`.
- `can_run` decides for the context it gets, so it misjudges the other form of a
  command. Use `AccessService.decide` and `listed_slash_path`.
- `Context.send` posts publicly once an interaction has expired. `TLEContext` raises
  `PrivateAnswerExpired` instead.
- A removed slash form still looks attached. Only the tree shows that it is gone.
- A group's checks don't run for its subcommands.
- A cooldown set below the command decorator is shared by all copies of the command.
- A cooldown counts a mistyped command, unless it has `cooldown_after_parsing=True`.
- Archived threads leave the cache, so never store a thread's ID for later posts.
- An uncached thread has no parent, so a `;` command there is refused.
- An optional channel on `;` reads unknown text as no channel. Use a converter.
- `send_help` sends nothing without a help command. `TLEContext` replaces it.
- Setting `bot.tree.interaction_check` hides the check of `AccessTree`.
- A post that may pass Discord's limits fails whole. Split it with
  `discord_common.embed_pages` and `embed_batches`, and size a message's text to
  `discord_common.MESSAGE_LIMIT` by measuring it, as `standings.make_pages` does.

### Texts

`test_command_texts.py` and `test_feature_texts.py` check most rules. They don't check
these:

- Use plain technical English and British spelling, and write to "you".
- Write "Codeforces" and "virtual contest" in prose, not "cf" and "vc".
- `/help` joins the lines of a paragraph, keeps list items apart, and shows rows with
  ` | ` as a table.
- Discord shows a mention in a code span as plain text.

### Checks

CI runs these, with every Python that `requires-python` allows for the tests, 3.11
to 3.15. It also audits the dependencies and builds the image. In CI, `pytest
--cov=tle` fails if coverage, rounded to a whole percent, is below `fail_under` in
`pyproject.toml`, and a failed upload to Codecov fails the job.

```sh
pip install ".[test]" ruff==0.9.7 mypy==2.3.1
pytest
ruff check . && ruff format --check .
mypy tle
```

mypy turns no error code off for `tle.cogs` or `tle.util`, in `pyproject.toml` or in a
module's `# mypy:` comment. A `# type: ignore` names
its code and says why after it, as in `# type: ignore[arg-type]  # why`;
`test_typing_rules.py` checks both.

Tests that boot the bot skip without PyGObject (`gi`), so on Windows most likely only
CI runs them. Tests of live sites need `KCPC_NETWORK_TESTS=1`.

## 4. Open work

Nothing here has a date. Each item was open in the code when this was written.
`ROADMAP.md`, `AUDIT.md` and `TESTING_PLAN.md` are older, and list finished work as
open.

### Good first tasks

| Task | Start in | Note |
| --- | --- | --- |
| Add an algorithm topic | `features/algo/catalog.py` | See the recipe |
| Add a clist.by site | `features/contests/sources.py` | Needs a free clist.by key to try |
| Let admins set `reminder_minutes` | `features/contests/cog.py`, `features/workshops/cog.py` | The engine already uses the setting; copy `start-posts` |
| Make `;meta git` work in Docker | `tle/cogs/meta.py`, `Dockerfile` | The image has no git and no repository |
| Write module docstrings | `tle/cogs`, `tle/util` | A good way to learn the code |
| Set ruff's target to `py310` | `ruff.toml` | The project supports Python 3.10 |
| Add Dependabot | `.github` | `uv.lock` exists: Dependabot's `uv` and `github-actions` ecosystems can keep it and the workflows' actions current |
| Remove unused code | `constants.TEMP_DIR`, the `codeforces.com` host policy | Rename `_PLANNED_FEATURES` too: all of them exist |

### Larger tasks

| Task | Start in | Note |
| --- | --- | --- |
| Link more sites | `features/accounts/service.py` | A site needs a public profile field that bots may read |
| Edit a club contest, or undo `settime` | `features/contests/repo.py` | Its name and link are fixed, and only its time can change |
| Post AtCoder Heuristic results | `features/contests/results.py` | Needs a second rating and baseline |
| Give `;` commands slash forms | `tle/cogs/graphs.py`, `tle/cogs/duel.py` | Most plots take free-form arguments |
| Split logic from Discord in TLE's cogs | `tle/cogs` | KCPC's features are the model. #72 did it for the duel rules (`tle/util/duel_rules.py`), the data behind six plots (`tle/util/plot_data.py`), rated virtual contests (the `RatedVc` cog, sharing `tle/util/standings.py` with `;ranklist`) and contest reminders (the `Reminders` cog, sharing `tle/util/contest_format.py` with `/clist`); the other commands still mix them |
| Remove the globals of `codeforces_common` | `tle/util` | The import cycle is the obstacle |
| Remove `/kcpc status`'s pointer to `;meta tasks` | `features/admin/cog.py` | `JOBS_MOVED_TEXT`, kept a release after #103 moved KCPC's jobs there |
| Add a health check | `Dockerfile` | Needs a sign of life first; the only HTTP server is optional |
| Keep rated virtual contests working when a member leaves or a contest disappears | `tle/cogs/rated_vc.py` | Left from #22: the results post leaves out members who left, and a contest gone from the cache stalls its watcher (its results post doesn't need it) |
| Look up the rest without reading whole tables | `tle/util/db/user/duels.py`, `tle/util/db/user/gitgud.py`, `tle/util/db/user/rated_vcs.py`, `tle/cogs` | Left from #21: the duel lookups by status, gudgitters, and the lookups per member in rated vcs, `;vcrating` and `;duel profile`. Also `ANALYZE`, which changes every plan |
| Copy the backups off the machine | `docker-compose.yaml` | The daily copies are on the same disk as the databases |
| Let members delete their data | `tle/util/db`, `tle/kcpc/core` | `/unlink atcoder` removes only that link |
| Test against a real Discord server | `tests` | Needs a test server and token |

### Blocked, or needs the owner's decision

| Task | Waits for |
| --- | --- |
| Duels and gitgud per server: their lists, ratings and points | A rule to split existing rows; each now records its server (#61), but those before don't |
| One reminder system | KCPC's engine first: reminders close together, a command for its reminder times, the non-standard round filter, a finished list, a channel and role per platform, and a way to remind with KCPC off. Until then TLE's reminders step back where KCPC's contest reminders post Codeforces rounds (#73) |
| One results system | A choice: TLE's `;roleupdate channel` overlaps with KCPC's results posts |
| Fewer ways to link Codeforces | A choice between `/link codeforces`, `/handle identify` and `;handle set` |
| Post times per server | A choice: slots and delivery keys use the club's time |
| ICPC start times | A source that has them |

### Not planned

- Support for many clubs, or for more than one process.
- Translation.
- Moving TLE's tasks to `discord.ext.tasks`.
- Renaming commands that start with an underscore: the rule table decides access.
- Optimising the presence task or the rating calculator without a profile.
