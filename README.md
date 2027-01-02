# TLE ― The Competitive-Programming Discord Bot

TLE is a feature-packed Discord bot aimed at competitive programmers.
It can recommend problems, show stats & graphs, run duels on your server
and manage starboards, with slash commands and the `;` prefix. Each
server's admins choose where its commands answer publicly, and can limit
who may use each one (see §3).

To set it up on your own server, follow [INSTALLATION.md](INSTALLATION.md).

---

## 1 · Features (quick glance)

| Cog | What it does |
|-----|--------------|
| **Codeforces** | problem / contest recommender, rating changes, user look-ups |
| **Contests** | upcoming, live and finished contests, and ranklists |
| **Reminders** | pings a role before each Codeforces contest (`;remind`) |
| **RatedVc** | rated virtual contests: sign-ups, standings, results and ratings |
| **Dueling** | duels between members on Codeforces problems, with duel ratings |
| **Graphs** | rating distributions, solved-set histograms, etc. |
| **Handles** | link Discord users to Codeforces handles, rank roles |
| **Meta** | how the bot is doing; the bot owner's restart and server list |
| **Starboard** | reposts popular messages in a channel |
| **CacheControl** | the bot owner's commands that reload the Codeforces caches |
| **Help**, **Access** | `/help` for everyone, and `/access` for admins (see §3) |

All graphs require cairo + pango; the Docker image already contains
everything.

### Notes on TLE's commands

- **Cooldowns.** Heavy commands, which ask Codeforces for a lot or draw plots,
  can be used only so often by each member: `/gitgud`, `/upsolve`, `;gimme`
  and `/duel complete` once every 10 seconds; `;stalk`, `;mashup`, `;vc`,
  `;fullsolve`, `;teamrate`, `;vcrating`, `;duel challenge`, `;duel rating`,
  `/gudgitters` and each plot once every 20 seconds; `;ratedvc` and
  `/handle unmagic` once a minute. `;ranklist`
  works once every 30 seconds in each server. Used too soon, a command says
  when it works again, and `/help` shows each command's cooldown. A mistyped
  command doesn't count, nor does one refused before it asks Codeforces
  anything, such as `/gitgud` while you have a challenge, `;ratedvc` outside
  its channel or `;ranklist` of a contest the bot doesn't know.
- **Arguments.** An argument a command can't use is answered with the
  reason. A refused filter, tag, rating or number doesn't count towards the
  cooldown, as Codeforces wasn't asked. An empty argument (`""`) is skipped,
  except where a command needs a member, which it names nobody as, and a tag
  or country given twice counts once. `;gimme` takes a
  rating that is a multiple of 100 from 800 to 3500, as `;duel challenge`
  does; the filters `r>=` and `r<=` take a rating of up to 4 digits, and the
  date filters a year from 1970. In the plots, `phase_days=` takes 1 to
  10000, `b=` 1 to 1000 and `s=` 1 to 100, and `/plot cfdistrib`'s contest
  count 0 to 1000. `;teamrate` counts a player at most 1000 times (`*1000`), and
  `;remind here` posts up to 10 reminders, each from 1 to 43200 minutes (30
  days) before a contest and each given once.
- **One at a time.** `;vc` and the heaviest plots, `/plot cfdistrib`,
  `;plot centile`, `;plot country` and `;plot visualrank`, each run one at a
  time in a server: used while it runs, one says it is already running. Every
  plot, in any server, is drawn after the one before it, but on the side:
  other commands, buttons and reminders keep answering while plots are drawn.
- **Codeforces is busy.** Every request to Codeforces, the whole bot's, waits
  its turn, a second apart. A command whose request would wait more than 15
  seconds says that Codeforces is busy, to try again in a minute, rather than
  wait, so that nobody can keep the queue growing; its cooldown doesn't count.
  Scheduled rank updates, reminders, a rated virtual contest's standings, the
  trusted role's check and the bot's other background work always wait their
  turn, even when a command started them, and so do the staff's commands that
  go through many contests or members: `;cache`, `/roleupdate now` and
  `;handle unmagic_all`, and `/roleupdate publish` once it has the contest's
  rating changes.
- **Roles the bot gives.** Before it gives any role, rank, trusted or ping,
  the bot checks it: not @everyone, not managed by Discord or an integration,
  below the bot's highest role, not one of TLE's admin, moderator, purgatory
  or developer roles, and with no moderation permission (Administrator,
  Manage Server, Roles, Channels, Messages, Webhooks, Nicknames, Events,
  Threads or Expressions, Kick, Ban, Timeout, Mute, Deafen or Move Members,
  Mention Everyone, View Audit Log), and a rank or ping role may not be one of
  TLE's roles at all, the trusted role included. **A server
  whose rank roles grant one of those must remove it**, or the bot gives
  them no longer. Rank roles and the ping roles are chosen once per server
  and kept by ID, so renaming them changes nothing: at first, the one role
  named after the rank (such as Expert) or **Duelist** / **Virtual
  Contestant**; with two of that name, none, until an admin chooses one with
  `/access role`. `/access show` lists each of these roles, and what is
  wrong with any, with the fix.
- **Ping roles.** `/role` gives or takes the duel and virtual contest ping
  roles. Create them just for pings: no permission beyond @everyone's, below
  the bot's highest role, no channel overwrites, and not a rank's role (the
  one chosen for a rank, or any role named after a rank, such as Expert,
  which the rank update takes from linked members), or `/access role` and
  `/role give` refuse them: a member who gave themselves a rank's role would
  keep it, as the rank update only touches members with a linked handle. The same goes for the contest reminder role that
  `;remind here` sets: it refuses any other, and `/remind on` refuses a
  stored role that has become unsuitable. KCPC's ping roles (`/kcpc role`,
  `/notify`) follow the same rule. Taking a role away (`/role remove`,
  `/remind off`, `/notify … off`) works on a rank's role. `/remind off` refuses only a role
  whose removal could raise a member's rights, such as one of TLE's roles or
  one that a channel denies permissions. Reminders ping that role and nobody
  else. A reminder that Discord didn't take, after a server error or a
  timeout, is tried again until the contest starts. One that can't be posted,
  as its channel or role was deleted or the bot lacks a permission there, is
  reported in the log with the server and the cause. In a server where
  KCPC's contest reminders post Codeforces rounds (on, with a channel the
  bot can post in, following `codeforces`, and with a reminder time or start
  posts), TLE's reminders aren't sent, so each round gets one post;
  `;remind settings`, `;remind here` and `/remind on` say so.
- **The trusted role** is the one an admin chose with `/access staff-role`,
  or else the one `TLE_TRUSTED` names (by ID or name; if several roles have
  that name, the bot gives none, so choose the role).
  `/handle refer`, `;handle grandfather` and a handle rated 1900 or more
  before 11 September 2024 give it.
- **Referrals.** A trusted member makes another member trusted with
  `/handle refer`. Neither may be in purgatory, and bots can't be made
  trusted. A member who isn't a moderator or admin can make 3 members trusted
  in any 24 hours, in each server; the bot says when they can refer again.
  Each referral is kept, written to the log file and posted in the staff
  channel, naming both members without pinging them. The post is left out if
  there is no staff channel; if it is a forum, or the bot lacks Send Messages
  or Embed Links there, it is left out and the log file says so. A moderator
  sees who made a member trusted, and whom they made trusted, with
  `;handle referrals @member`, and takes the role away with
  `;handle untrust @member`, which lists the same. Both take a mention or an
  ID, so they work for someone who has left or was banned. The members they
  referred keep the role, so take it from each in turn if need be. Both work
  in the staff channel alone. Referrals made before this was added aren't
  known.
- **Rank roles.** With `/roleupdate auto on`, which is for admins, the bot
  updates every linked member's rank role after each rated round, and gives a
  linked member who rejoins theirs; with it off, members keep their rank roles
  until
  `/roleupdate now`. A member it can't update, as their rank has no role it
  may give, Discord refuses, or Codeforces no longer has their handle, is
  skipped, and
  the others are updated all the same. `/roleupdate now` says how many it
  couldn't update, and why; after a round, the log gets one warning for each
  server. The rank changes are posted either way. A handle linked with
  `;handle set`, `/handle identify` or `/link codeforces` stays linked if the
  rank role can't be given then: the reply says so, and why. A contest rated
  while the bot was down still gets its rank update and post once the bot is
  back, if that is within 36 hours of the contest's end (TLE looks for a
  contest's rating changes that long); each server has it once, and a server
  the bot joined after the contest was rated is left out.
- **Renamed handles.** Codeforces' handles ignore case, and so does the bot
  when it matches a member to a rating change or a cached account. A rank
  update, or a post of rank changes, saves a member's new handle when
  Codeforces answers their account under one, so the post finds them;
  `;handle unmagic_all` does it for every linked member at once,
  and `/handle unmagic` for yourself. Each handle is updated on its own, so
  one that can't be, as another member here has the new handle or Codeforces
  no longer has the account, stops none of the others, and the reply counts
  and lists those changed, skipped and failed. `;handle list` shows a member
  whose account isn't cached yet, with no rating.
- **Members who leave.** Rank updates and `;handle list` leave out the
  handles of members who left. Every 6 hours the bot marks the handles of
  members who left inactive, and of those who came back active again, in
  case it missed them while offline; `/_updatestatus` does it now. Both skip
  a server that is unavailable, or whose member list hasn't fully loaded, and
  refuse to mark at least 10 handles, and more than half of the active ones,
  inactive at once: the task logs a warning, and `/_updatestatus force:true`
  does it anyway.
- **Ranklists.** Codeforces' public standings list only official
  contestants, and in some rounds, such as Div. 2, Div. 3 and Educational
  rounds, only those it trusts, ranked among themselves. So until a
  contest's rating changes are out, the ranks and predicted rating changes
  of `;ranklist` count only the contestants listed, and members left out
  aren't shown. Once the rating changes are out, everyone takes their
  official rank, and members left out appear marked `*`, with only their
  official rank and rating change. Virtual and out-of-competition
  contestants no longer appear, and `+official` leaves out the contestants
  that an Educational round doesn't rate. A ranklist's footer says which
  ranks it shows.
- **Rated virtual contests.** `;ratedvc <contest_id>` works only in its
  channel, which must be a bot channel that members can read, so not the
  staff channel; `/set_ratedvc_channel` and `/access show` warn when it
  isn't. It posts a sign-up, one at a time in a server: nobody takes part
  without pressing its Join button, and at most 25 members can join. Join
  asks Codeforces whether the member has submitted to the contest. After 5
  minutes the contest starts for those who joined, and pings only them. A
  member leaves with the Leave button under the sign-up or under the start,
  or with `;ratedvc leave`, until the contest ends. Leaving costs nothing
  until the contest's first standings, posted within 5 minutes of its start;
  when the last one leaves then, the contest ends. After, the contest still
  rates a member who leaves, on what they had sent when they left; they
  can't join another until it ends, and when everyone has left, it ends
  within 5 minutes and rates them. The buttons follow who may use `ratedvc` (Join) and
  `ratedvc leave` (Leave), and whether this server switched them off. A
  restart drops an open sign-up, so post it again; contests that have
  started go on, but the Leave button under their start stops working, so
  leave with `;ratedvc leave`. Moderators take a member out with
  `;_unregistervc`, at any time, so that the contest doesn't rate them.
  The bot scores each member from their own virtual submissions, by
  Codeforces' rules, so it takes only contests in Codeforces or ICPC format.
  Members start the contest on Codeforces as a virtual contest, on their
  own, within 10 minutes of its start; what they submit after the time it
  gives them doesn't count. The bot keeps one standings message for each
  contest and edits it every 5 minutes, with the time of the update, instead
  of posting new ones; if someone deletes it, the next update posts it again.
  The standings rank members among the contestants that Codeforces lists,
  and their rating changes are predicted among everyone Codeforces rated in
  the contest, at the official rank that their score would have earned. At
  the end the message shows the final standings, and the results follow in
  as many messages as they need, each marked `part 1/2` and so on. If the
  results can't be posted, the bot tries again every 5 minutes, after a
  restart too, in the channel where it started, and never posts a part
  twice: to check, it needs Read Message History there. If more than 1000
  messages come before it can check, it gives up and logs a warning. When
  everyone leaves a contest, its standings message is deleted.
- **Gitgud.** A challenge is judged with the account you had linked where you
  got it, followed if you rename it on Codeforces, by an accepted solution of
  that problem sent after you got it: the same problem in another contest,
  such as the other division's, doesn't count. `/gotgud` and `/nogud` work
  only in the server where you got it, and a moderator's `;_nogud` only
  there. Once you can't use them there (you left that server, the bot left
  it, or `ALLOWED_GUILD_IDS` leaves it out), they work anywhere, and
  `;_nogud` where the member linked a handle. A challenge given before this
  was kept is judged with the handle linked where it is claimed, from any
  server, and `;_nogud` acts on it only where the member linked a handle.
  Points are shared by every server.
- **Duels.** `/duel recent` and `/duel ongoing` show only duels between
  members of this server. The Accept, Decline and Withdraw buttons under a
  challenge follow who may use `duel accept`, `duel decline` and
  `duel withdraw`, and whether this server switched them off, but not
  channels. `/duel selfregister` needs a Codeforces handle linked first, with
  `/link codeforces`.
  A duel is judged with the accounts its duelists had linked where it was
  given, followed if they rename them on Codeforces, and only by solutions
  sent once it began. `duel accept`, `duel complete`, `duel draw`,
  `duel invalidate` and a moderator's `;duel _invalidate` work only in the
  server where it was given, until the member can't act there (they left
  it, the bot left it, or `ALLOWED_GUILD_IDS` leaves it out); `duel decline`
  and `duel withdraw` work anywhere. After a challenge is declined,
  withdrawn or expires, its challenger can't challenge that member again for
  10 minutes, so that nobody is pinged by challenge after challenge; the
  member challenged can challenge them back at once. Duel ratings are shared by every server
  the bot is in. A duelist can always end their own duel, even with someone
  who left. Someone who isn't a member is shown by the Codeforces handle
  they linked in this server, else as `member <ID>`, and is never pinged.
  Outside the server a duel was given in, as for a duel given before servers
  were kept, `;duel _invalidate` acts only on duels whose duelists both
  linked a handle in this server (kept after they leave). `;_unregistervc`
  acts only on rated virtual contests started here. A challenge still
  expires after a restart, and a draw offer is kept.
- **Starboard.** Messages in the staff channel and its threads, in private
  threads, and in channels that some readers of the starboard channel can't
  see, by their roles or their own permissions, are never reposted. Messages
  in an age-restricted channel go only to an age-restricted starboard, and a
  spoiler stays hidden in the repost. Deleting a message deletes its reposts,
  unless admins switch that off with `/starboard follow_deletes on:False`.
- **The bot owner's commands.** `;meta guilds` sends the list of the bot's
  servers by direct message, never to a channel; `;meta kill` stops the bot,
  even if part of it fails to close; `;meta backup` copies the databases now
  (see §6); `;meta tasks` shows every background job: TLE's tasks, such as
  the cache updates, the backups' jobs, and KCPC's jobs while KCPC runs: when
  each next runs, when a task last ran or a job's last slot was done (a failed
  run leaves the slot as it was), and its failures (a backup copy that fails
  counts for its database, not its job: it warns in the log channel, and
  `/kcpc status` shows the copy as late after 26 hours); `;cache …`
  reloads the Codeforces caches that every server shares. `;meta backup` and
  `;meta tasks` can show file paths and errors, so they answer only in the
  staff channel.

### KCPC club features

The bot also runs the KCPC club's own features (in `tle/kcpc`), added in
phases. So far it reminds members of the club's workshops on Luma and of
contests: Codeforces, AtCoder, ICPC and the club's own, and with a clist.by
account, CodeChef, LeetCode, TopCoder and the ICPC World Finals. After
Codeforces and AtCoder contests, it posts how members' ratings changed.
Members can also link their Codeforces and AtCoder accounts, for profiles and
server leaderboards. Each Friday it posts a problem from Codeforces or
AtCoder, with its solution the Friday after, and `/randproblem` gives members
a random problem by topic and difficulty. On the 1st of each month it posts
an algorithm of the month: a data structure or algorithm to learn, with where
to read about it.
`tle/kcpc/__init__.py` outlines how it is put together. KCPC keeps its data
in its own database, `data/db/kcpc.db`, and doesn't run when the bot is
started with `--nodb`.

Every extension, TLE's or KCPC's, can be switched off with
`DISABLED_EXTENSIONS`: e.g. `tle.duel,tle.graphs,tle.starboard`, or `kcpc`
for all of KCPC. `tle.contests` (the contest list and ranklists),
`tle.reminders` (contest reminders) and `tle.rated_vc` (rated virtual contests)
are switched off apart: a bot that switched reminders off with `tle.contests`
alone needs `tle.reminders` too, or the reminders set up before post again. KCPC's extensions are `kcpc.admin` (`/kcpc`),
`kcpc.workshops` (workshop reminders, `/event` and `/kcpc workshops`),
`kcpc.contests` (contest reminders and results, `/contests` and
`/kcpc contests`), `kcpc.accounts` (account linking, `/link`, `/unlink`,
`/profile`, `/rank` and `/kcpc accounts`), `kcpc.problems` (the weekly
problem, `/randproblem`, `/weekly` and `/kcpc weekly`), `kcpc.algo` (the
algorithm of the month, `/algo` and `/kcpc algo`) and `kcpc.notify`
(`/notify`). KCPC's own settings are all optional: `KCPC_TIMEZONE`,
`KCPC_DB_PATH`, `HTTP_USER_AGENT`, `LUMA_CALENDAR_ID`, `ICPC_CONTEST_CODES`,
`CLIST_USERNAME` and `CLIST_API_KEY` (see §5 and `.env.example`).

Server admins set KCPC up with `/kcpc` (or `;kcpc`). It needs the Manage
Server permission or the admin role (§3). Discord only shows `/kcpc` to
members with Manage Server, so give admins who only have the role access
under Server Settings → Integrations (see §3). Like most staff commands,
`;kcpc` works in the staff channel only. `/kcpc` answers only you, wherever
you use it.

```text
/kcpc show                            every feature's settings in this server
/kcpc channel workshops #workshops    where a feature posts (checks the bot, and you, can)
/kcpc role workshops role:@Workshops  a pings-only role its posts mention (optional)
/kcpc enable workshops                turn it on (/kcpc disable turns it off)
/kcpc status                          post counts and recent skips (the bot owner also sees extensions)
```

`/kcpc status` is for developers (`TLE_DEVELOPER`) as well as admins, and
works in the staff channel alone: developers without Manage Server use
`;kcpc status` there, or `/kcpc status` once an admin shows `/kcpc` to the
developer role (Server Settings → Integrations, see §3). Only the bot owner
sees KCPC's extensions, on `/kcpc status`, which answers privately. KCPC's
jobs and their last errors are on `;meta tasks`, with every other background
job: only the owner can ask, and it answers in the staff channel. A site that is down doesn't count as a failure of the
jobs that read it, such as `problems.refresh` and the syncs
(`contests.sync.*`, `workshops.sync`): they keep what they have, try again,
and warn in the log channel if it lasts (see §5).

If Discord may not have received a post, the bot looks for it in the channel
before sending it again, and never sends it again unchecked: without View
Channel or Read Message History there, it warns in the log channel (once a
day at most) and waits until the post is out of date. It doesn't send it again either once the
feature is off, or the event it was about has changed.

The features are `algo`, `contests`, `weekly` and `workshops`.

#### Workshop reminders

To have the bot remind a server of the club's workshops:

```text
/kcpc channel workshops #workshops          where the reminders go
/kcpc role workshops role:@Workshops        a pings-only role they mention
/kcpc workshops calendar <ID or iCal link>  the club's Luma calendar
/kcpc enable workshops                      start reminding
```

The calendar is its ID (`cal-…`) or its iCal link, from "Add to calendar" on
the calendar's Luma page. A server that sets none follows `LUMA_CALENDAR_ID`.
The bot reads the calendar every 10 minutes (`/kcpc workshops sync` reads it
at once) and reminds members 24 hours and 1 hour before each workshop. If a
workshop they were reminded of moves, is cancelled or comes back, it tells
them. Luma drops cancelled events from the calendar, so a workshop counts as
cancelled once three reads in a row have missed it, the last at least 20
minutes after it was last listed (about half an hour; `/kcpc workshops sync`
can't hurry this). If more than half of four or more upcoming workshops vanish
at once, as a glitch at Luma would look, the bot still applies the rest of the
calendar at once, but counts the missing ones as cancelled only after six reads
over at least 50 minutes (about an hour). A workshop the calendar still lists
but the bot can't read, such as one with a garbled start, is kept as it was
and never counts as missing; the log channel gets a warning the first time.

Members can use:

```text
/event next                the next workshop
/event this-week           this week's workshops, Monday to Sunday
/notify workshops on|off   get the workshop pings, or stop them
```

`/notify` gives members the feature's ping role, or takes it away. For that
the bot needs the Manage Roles permission, and its highest role must be above
the ping role (Server Settings → Roles). As any member can have it, the ping
role must be just for pings, and `/notify` refuses any other: a role with a
permission that @everyone lacks, one that changes what members can do in a
channel (such as a member or verified role), one of TLE's roles (admin,
moderator, trusted, purgatory or developer), or a Codeforces rank's role
(the one the bot gives for a rank, or any role named after one). TLE's self-service roles follow the same rule. `/kcpc role`
tells admins which of these it is; `/notify` tells members less. `/notify …
off` still takes away a role that has since become a rank's.

`/kcpc channel` needs you to be able to see the channel and send messages in
it: the bot's posts there ping the feature's role.

#### Contest reminders

To have the bot remind a server of upcoming contests:

```text
/kcpc channel contests #contests                 where the reminders go
/kcpc role contests role:@Contests               a pings-only role they mention
/kcpc contests platforms codeforces atcoder      which platforms (all by default)
/kcpc contests start-posts on                    also post as each contest starts
/kcpc contests results off                       no results posts (on by default)
/kcpc enable contests                            start reminding
```

The platforms are `codeforces`, `atcoder`, `codechef`, `leetcode`,
`topcoder`, `icpc` and `manual` (the club's own contests, see below); a server
follows all of them until it picks some with `/kcpc contests platforms`. The
bot reads Codeforces every 5 minutes (from TLE's own copy of its contest
list), AtCoder every 30 minutes, icpc.global every 6 hours and clist.by (see
below) every 30 minutes; the bot owner's `/kcpc contests sync` reads them all
at once. It reminds members an hour before each contest, with one message for
contests that start together, such as a Div. 1 and a Div. 2 round, and with
start posts on, it posts again as they start. If a contest they were reminded of moves, is
cancelled or comes back, it tells them. A Codeforces, AtCoder, CodeChef,
LeetCode or TopCoder contest that drops off its site's list before it starts
counts as cancelled once three reads in a row have missed it, the last at least
20 minutes after it was last listed. One that has started never does: AtCoder
drops contests from its list as they start. ICPC contests, the regionals and
the World Finals, are never cancelled this way, because the bot reads only some
ICPC contests; the bot owner can still move one with `/kcpc contests settime`.
A contest that a site still lists but the bot can't read, such as one with a
garbled start time, is kept as it was and never counts as missing; the log
channel gets a warning the first time. If the bot can read none of a site's
contests, the whole read counts as failed instead, and the log channel hears of
it after three failed reads in a row.

CodeChef, LeetCode, TopCoder and the ICPC World Finals come from clist.by,
which lists the contests of many sites, once `CLIST_USERNAME` and
`CLIST_API_KEY` are set (see §5). To get a key, sign up for a free account at
[clist.by](https://clist.by), then open its API documentation page,
<https://clist.by/api/v4/doc/>, which shows your username and API key. The
World Finals count as `icpc` contests. Without the key, the `codechef`,
`leetcode` and `topcoder` platforms have no contests; admins can narrow a
server's platforms with `/kcpc contests platforms`. CodeChef's events that
aren't contests, such as its Placement Prep Weekends, are left out.

ICPC contests come from icpc.global: those in `ICPC_CONTEST_CODES` (see §5).
icpc.global gives only the dates of their events, so each is listed by its
event's first day, as "time TBA", and gets no reminders until the bot owner
sets the contest's own time with `/kcpc contests settime`. Until then, a
contest whose event lasts several days, such as NWERC (27-29 November 2026),
drops out of `/contests upcoming` from that first day. The bot owner can also
add the club's own contests:

```text
/kcpc contests settime <contest> <start> [duration]  set a contest's time
/kcpc contests add <name> <start> <duration> [url]   add a club contest
/kcpc contests remove <contest>                      remove a contest added with add
```

A start is in the club's time zone (`KCPC_TIMEZONE`), as
`YYYY-MM-DD HH:MM` (in quotes with `;kcpc contests add`), and a duration is
like `2h`, `90m` or `1h30m`. As you type the contest, `settime` suggests
upcoming contests. It works for any contest that isn't cancelled, and the time
it sets stays, whatever the site says later (if the site later moves the
contest away from that time, the bot posts a warning to the log channel,
`LOGGING_COG_CHANNEL_ID`, and `settime` can change the time again); without a
duration the contest keeps the one it has. If a contest members were reminded
of moves or is removed, they are told.

KCPC is built for one club, so all the servers the bot is in share its
contests. A club contest, or a time set with `settime`, reaches every server
that follows the contest's platform (`manual` for club contests, which servers
follow unless they pick platforms without it). That is why
`/kcpc contests add`, `settime`, `remove` and `sync` are the bot owner's
commands (see §3), which work in any channel; they stay in the slash list of
`/kcpc`, but refuse everyone else. Keep the bot in the club's own servers
only (`ALLOWED_GUILD_IDS`, and in the Discord Developer Portal, under Bot,
turn off Public Bot), and try these commands with a separate test bot.

Members can use:

```text
/contests upcoming [platform]   the next 10 contests (also plain ;contests)
/contests live                  the contests running now
/notify contests on|off         get the contest pings, or stop them
```

After each Codeforces and AtCoder contest of the server's platforms, the bot
posts the results in the same channel, without a ping: each member who took
part, with their handle and how their rating changed (old → new, and by how
much), the biggest gains first, and on Codeforces their place and any change
of rank, such as Pupil → Specialist. It lists members who linked the account
(`/link`, or TLE's `;handle set` for Codeforces) and are still in the server,
up to 30 of them (fewer if their lines are long), then how many more there
are, and a contest in which no member was rated gets no post.

Codeforces results are posted as soon as TLE has read the contest's rating
changes: usually a few hours after the contest, or the next day after a round
with a 12-hour open hacking phase (Educational, Div. 3 and Div. 4 rounds). The
bot reads them from TLE's own copy, so it asks Codeforces for nothing more,
and after a restart it catches up on the contests of the last 48 hours.
AtCoder lets bots read only users' profiles: their rating and how many rated
contests they have taken part in. So in the last half hour of an ABC, ARC or
AGC, the bot reads the profile of each member's linked AtCoder account, then
reads them again from 15 minutes after the end, every 30 minutes for up to 6
hours, until their ratings change. If the bot is down from before it sees
them change until those 6 hours run out, the contest gets no post. AtCoder
results have no places, as AtCoder's standings are off limits to bots.
Heuristic contests (AHC) and other series get no results posts.

While the bot reads for one AtCoder contest, another may end. A member's
rating change then goes to the contest that ended first, unless the member's
profile, read for the later contest over an hour after the first ended,
showed that they hadn't taken part in the first. So a member's change can go
to the wrong contest when two contests end together, when AtCoder rates both
between two of the bot's reads, when it rates the first over an hour after
its end, or when a contest ends less than an hour and a half after one that
no member took part in.

On a new install, the bot posts no results of contests that ended before it
started. Admins turn the results posts off, or on again, with
`/kcpc contests results off|on`, for Codeforces and AtCoder alike.

TLE's own contest reminders (`;remind`) also ping for Codeforces rounds. They
step back by themselves wherever KCPC's contest reminders post Codeforces
rounds: while KCPC's are on, have a channel the bot can post in, follow
`codeforces` and have a reminder time or start posts, TLE's aren't sent, so
each round gets one post. To keep TLE's for Codeforces (with their own times,
role and channel) and KCPC's for the other sites, take
`codeforces` out with `/kcpc contests platforms`; KCPC then posts no Codeforces
results either, and its lists leave Codeforces out unless a member asks
`/contests` for it. If KCPC isn't running, or can't post in its channel when a
TLE reminder is due, that reminder is sent as before, and the round may then
get KCPC's post too (sent earlier, or once its channel works again before the
start); KCPC breaking after the last of TLE's reminders for a round stepped
back still leaves that round without one.

Results are another matter: they don't step back by themselves.
TLE's `;roleupdate channel here` posts the rank changes and the top rating
gains of a server's members after each rated Codeforces round, in the channel
where it was run. A server that wants one post per round should turn off one
of them: TLE's with `;roleupdate channel off`, or KCPC's with
`/kcpc contests results off`, which stops its AtCoder results too. Choosing
TLE's channel is for admins; a moderator's `;roleupdate publish 1950` posts
one finished contest's rank changes, in the channel where it is run. The
channel command was part of `roleupdate publish`, so every limit on
`roleupdate publish`, whenever it was set, holds for `roleupdate channel`
too, and `/access limit` lists both.

#### Account linking

Members link their Codeforces and AtCoder accounts to show their ratings and
compare them within the server:

```text
/link codeforces <handle>   link your Codeforces account
/link atcoder <handle>      link your AtCoder account
/link verify <platform>     finish linking (the same as the Verify button)
/unlink atcoder             unlink your AtCoder account
/profile [member]           linked accounts, with rating, peak and rank
/rank [platform]            the server's leaderboard (Codeforces by default)
/handle show [member]       a member's linked handles
```

A member proves that an account is theirs with a token. `/link` replies, so
that only they see it, with a token such as `kcpc-1a2b3c4d5e` and the steps: put
it in the account's Affiliation on AtCoder (<https://atcoder.jp/settings>), or
its Organization on Codeforces (<https://codeforces.com/settings/social>),
save, then press Verify under the reply (or use `/link verify`). The token
lasts 10 minutes, and `/link` again gives a new one. Once the account is
linked, remove the token from the profile again. A handle can be linked to
only one member of a server. Each `/link` command can be used once every 10
seconds by each member, and the Verify button follows `/link verify`'s rule:
who may use it, and whether this server switched it off, but not channels.
Verifying, with the button or `/link verify`, also works once every 10
seconds for each member, as each try asks the site for the profile.

Links stay when a member leaves the server, for if they come back. An AtCoder
account that a member who left had linked is free, though: whoever proves it
is theirs takes the link over. Admins (Manage Server or the admin role)
can unlink anyone's AtCoder account, e.g. one that a member linked but isn't
theirs, so that its owner can link it:

```text
/kcpc accounts unlink <handle>   unlink an AtCoder account, whoever linked it
```

It needs the `kcpc.admin` extension. Without it, only the member who linked an
AtCoder account can unlink it, with `/unlink atcoder`.

`/profile` and `/rank` show the ratings the bot last read. Every 6 hours it
reads the ratings of the accounts its servers' members have linked, and
`/profile` reads a member's again if they are more than an hour old (if the
site doesn't answer, it shows the older ratings and says so). `/rank` lists
the server's linked members by rating, unrated last, 10 to a page, and shows
where you stand.

A Codeforces account linked with `/link codeforces` is shared with TLE: it
sets the handle that `;handle set` sets, which TLE's own features, such as
gitgud, duels and the rank roles, use. The member gets the role for their
rank, so the server needs TLE's rank roles, and the bot needs the Manage Roles
permission with its highest role above them. If the role for a rated
account's rank is missing, `/link codeforces` says so before giving a token. A
member who already has a Codeforces handle can't link another, and
`/unlink codeforces` can't remove it: moderators and admins change it with `;handle set` and remove it with
`;handle remove`, which have no slash form. TLE keeps the handle of a member
who leaves, for if they come back, so nobody else can link it until it is
removed. Where Codeforces OAuth is set up, TLE's `/handle identify` links a
Codeforces account too. After signing in, a page names the Codeforces
account, the Discord account by its username, and the server, and nothing is
linked until that browser ticks the box that says the Discord account is
theirs and presses Link there, within 5 minutes; Don't link links nothing. So a
sign-in link forwarded to someone else gets nobody their account unless they
choose to give it. The member is told privately how it went, and never who
signed in when it wasn't confirmed. A handle set meanwhile by a moderator or
with `/link codeforces` cancels the sign-in. AtCoder
links are KCPC's own, and TLE's features don't use them.

#### Weekly problem and /randproblem

To have the bot post a weekly problem in a server:

```text
/kcpc channel weekly #weekly-problem   where the problems and solutions go
/kcpc role weekly role:@Weekly         a pings-only role each problem mentions
/kcpc enable weekly                    start posting
```

`/randproblem` needs none of this: it works in every server where the
`kcpc.problems` extension is loaded, whether or not the weekly problem is on.

Every Friday at 12:00 in the club's time zone (`KCPC_TIMEZONE`), the bot posts
the solution of last week's problem, then a new problem; only the problem
mentions the role. The first problem comes the next Friday, unless an admin
posts this week's at once with `/kcpc weekly post-now`: the first time the bot
starts with this feature, it posts nothing, even on a Friday afternoon. If the
bot is down at noon, it posts when it is back, up to 6 hours late; any later
and it skips that week, though `post-now` can still post it until the next
Friday.

A week's problem is the oldest in the server's queue, or else a random one as
the server's rotation says: a cycle of entries, one a week, each a platform, a
band and a topic. The bands go by Codeforces' ratings: easy is below 1200,
medium 1200 to 1599, hard 1600 to 1999 and expert 2000 and up. AtCoder's
difficulties (AtCoder Problems' estimates) are converted to Codeforces' scale,
so an AtCoder 1376 counts as a Codeforces 1752. The default rotation is
Codeforces easy, AtCoder medium, Codeforces medium, AtCoder hard, all on any
topic. Weeks take a rotation's entries in turn by the calendar, so a week
without a problem doesn't shift the cycle. If the entry's platform has nothing
to give, the problem comes from the other platform, in the same band on any
topic. A server never gets the same problem twice.

The bot reads the lists of problems from Codeforces' API (through TLE's
client) every 6 hours and from AtCoder Problems (kenkoooo.com) every day.
If a site is down, the bot keeps the list it has and tries again every 30
minutes, and at the 3rd failed try in a row it warns in the log channel. A
failed request to AtCoder Problems is also posted at once, by KCPC's HTTP
client (see §5).
Random picks, for the weekly problem and `/randproblem`, take Codeforces'
rated problems of standard rounds, leaving out April Fools, Kotlin Heroes and
other special contests as TLE does, and AtCoder's ABC, ARC and AGC problems
that AtCoder Problems gives a difficulty that isn't experimental: ABC from 042
and ARC from 058 on, and every AGC. The rotation takes Codeforces
problems only from contest 1000 on (mid-2018), as nearly all of those have an
English editorial.

The bot reads nothing from Codeforces but its API, which can't find a
contest's editorial, so a Codeforces problem's solution post gives the link an
admin set, or else the contest's page, where Codeforces lists the editorial
under "Contest materials". On AtCoder, the bot finds the editorials itself, on
atcoder.jp: the rotation picks only problems with an official editorial, and
the solution post links the best one (English text first, or an admin's link
instead) and the task's page of all its editorials.

Admins can choose the problems and see what comes next:

```text
/kcpc weekly queue <problem> [solution]   queue a problem, and its solution link
/kcpc weekly unqueue <problem>            take a problem out of the queue
/kcpc weekly solution <url> [week]        set a problem's solution link
/kcpc weekly rotation [entries]           show the rotation, or set it
/kcpc weekly preview                      what the next Friday will post
/kcpc weekly post-now                     post this week's problem now
```

A problem is a Codeforces problem, as `1520D` or its link, or an AtCoder one,
as `abc300_d` or its link. The queue holds up to 25 problems, which go out
oldest first, and refuses one the server has had, unless its post never went
out and its week is over. For an AtCoder problem queued without a link, the
bot looks up its editorials and says which one the solution post will link. A
solution link is a full http(s) URL of up to 300 characters. `solution` sets
the link of the problem for the Friday `week` (`YYYY-MM-DD`, as
`/weekly history` shows it), or without `week`, of the latest problem whose
solution hasn't been posted. A posted solution's link can't change, and a problem whose
post never went out, or more than 4 weeks old by the next post, gets no
solution post, so it takes no link.

A rotation has 1 to 52 entries, separated by commas or semicolons, each a
platform (`cf` or `codeforces`, `ac` or `atcoder`), a band and a topic (`any`
if left out), as in `cf easy, ac medium, cf medium graphs, ac hard`. Topics
are those of `/randproblem` (below); an AtCoder entry's can only be `any`.
`/kcpc weekly rotation entries:default` goes back to the default rotation, and
without entries the command shows the rotation, marking the entry of the next
post. `preview` shows when and where the next problem posts (or why it won't),
what it will be (the queued problem, or the rotation's entry), this week's
problem and where its solution link comes from, the queue and the rotation.
`post-now` posts any solution that is due and this week's problem, or says
that they are out already, or that Discord refused this week's problem
earlier, so that it can't go out again that week.

Members can use:

```text
/randproblem <topic> <difficulty> [platform]  a random problem
/weekly current                               the latest weekly problem
/weekly history                               the weekly problems so far
/notify weekly on|off                         get the weekly pings, or stop them
```

`/weekly current` (also plain `;weekly`) and `/weekly history` (newest first)
link each problem's solution once it is out. `/randproblem` picks from
Codeforces unless `platform` is `atcoder`. Its topic is `any`, a Codeforces
tag such as `dp` or `greedy`, or a group of tags: `graphs`, `math`,
`number-theory`, `strings`, `data-structures`, `searching`, `brute-force` or
`constructive`. Its difficulty is a band or a rating from 800 to 3500, on
Codeforces' scale on both platforms. Both are suggested as you type (with
`;randproblem`, put a topic of several words in quotes). A rating takes the
problems rated at or near it, looking up to 200 away if none is closer, and
the reply says when it had to. The reply hides the problem's tags behind a
spoiler.

AtCoder's problems have no topics, so with `platform: atcoder` the topic must
be `any`. For a member with linked accounts, `/randproblem` leaves out the
problems they have solved: on Codeforces by the handle TLE has for them (which
`/link codeforces` sets), and on AtCoder by the account linked with
`/link atcoder`. It checks for up to 10 seconds; if a site is slow or down, it
gives a problem anyway and says it couldn't check them all. Until the bot has
read the problems after a restart, `/randproblem` and `/kcpc weekly queue` ask
to try again in a few minutes.

#### Algorithm of the month

To have the bot post an algorithm of the month in a server:

```text
/kcpc channel algo #algorithms   where the topics go
/kcpc role algo role:@Algo       a pings-only role each topic mentions
/kcpc enable algo                start posting
```

On the 1st of each month at 12:00 in the club's time zone (`KCPC_TIMEZONE`),
the bot posts a data structure or algorithm to learn that month, such as
prefix sums, Dijkstra's algorithm or the segment tree: what it is for, how far
into the syllabus it is (beginner, intermediate or advanced), and links to its
articles on GeeksforGeeks and, where it has one, cp-algorithms. The post
mentions the role. The first topic comes on the next 1st, unless an admin
posts this month's at once with `/kcpc algo post-now`: the first time the bot
starts with this feature, it posts nothing, even on the 1st. If the bot is
down at noon, it posts when it is back, up to 24 hours late; any later and it
skips that month, though `post-now` can still post it until the next 1st.

The topic is picked at random from a list of about 40, the usual
competitive-programming syllabus from prefix sums to maximum flow. A server
doesn't get a topic again until it has had every one in the list; then the
list starts over. A topic whose post never went out doesn't count.

Admins can change the topic and see what comes next:

```text
/kcpc algo reroll     replace this month's topic with another, and post it
/kcpc algo post-now   post this month's topic now
/kcpc algo preview    the next post, this month's topic and the topics left
```

`reroll` picks another topic that the server hasn't had since the list last
started over, and posts it, saying which topic it replaces, if that one was
posted; the topic it replaces can come up again later. When this month's
topic is the last one left before the list starts over, there is none to
reroll to. While Discord hasn't confirmed this month's last post, `reroll`
asks you to try again in a few minutes; the bot confirms it by finding it in
the channel, which needs Read Message History there, and stops trying when
the next month's topic is due. `post-now` posts this month's topic,
or says that it is out already, or that Discord refused it earlier, so that
it can't go out again (`reroll` posts another). Before noon on the 1st, both
act on the month before, and their replies name the month. `preview` shows
when and where the next topic posts (or why it won't), this month's topic
and whether it was posted, and how many topics are left before the list
starts over.

Members can use:

```text
/algo current         this month's topic
/algo history         the topics so far
/notify algo on|off   get the algorithm of the month pings, or stop them
```

`/algo current` (also plain `;algo`) links the topic's articles, and
`/algo history` lists this month's and earlier months' topics, newest first.

---

## 2 · Quick start (production)

[INSTALLATION.md](INSTALLATION.md) covers the Discord application, the
configuration, the first start and the server's setup.

Compose restarts the bot after a crash or a reboot (`restart: unless-stopped`),
so the bot owner's `;meta kill` restarts it; stop it with
`docker compose stop`.

### Updating to a new release

```sh
git pull
docker compose build --pull    # fetch newer base images
docker compose up -d           # recreate the container on the new image
```

Coming from a version without the access rules of §3, follow the steps of
§4 too.

Coming from a version from before mid-October 2026, run
`;cache problemsets all` once after the update; it takes a while. From late
April 2026, Codeforces refused those versions' requests for standings, so
the bot lacks the problems of contests held alongside another, such as the
divisions of a round, or missing from Codeforces' problem list, that ended
more than 14 days before the update. Without them, `;vc` can recommend such
a contest to a member who took part in it, `;ratedvc` lets them join it, and
`;fullsolve` and `;plot extreme` leave it out.

---

## 3 · Access: where commands work, and who may use them

Every command has a rule: who may use it, and where it answers. Each
server's admins choose its bot channels and its staff channel with
`/access`, and can tighten any command's rule there.

### Bot channels and the staff channel

- **Bot channels** are where member commands answer publicly. Add them with
  `/access bot-channels add`. Elsewhere, member slash commands still work but
  answer only the member who used them, and member `;` commands are refused
  with a short note, deleted after 20 seconds.
- Commands that involve or ping other members work in bot channels alone,
  slash or not: `;duel challenge`, `/duel accept`, `decline`, `withdraw`,
  `draw`, `complete`, `invalidate` and `ranklist`, `;ratedvc`, `;ranklist`,
  `/vcratings`, `/gudgitters`, `;handle list`, `/handle refer` and `/rank`.
- **The staff channel** is where most staff commands work. Set it with
  `/access staff-channel`, and let only staff read it. It counts as a bot
  channel too. Outside it, staff slash commands answer only you and staff `;`
  commands are refused. A few moderator commands, such as `;handle set` and
  `/_nogud`, work in any bot channel, and a few, such as `/kcpc status`, work
  in the staff channel alone.
- A few setup commands act on the channel they are used in, such as
  `/starboard here` and `/set_ratedvc_channel`, so they work in any channel.
  They refuse threads: a thread closes after a while, and the bot then can't
  find it.
- A thread counts as the channel it is in.
- Until a server has a bot channel, no channel is one: slash commands answer
  privately everywhere, and member `;` commands are refused. Until it has a
  staff channel, or once its staff channel is deleted, staff `;` commands are
  refused too, except `;access` and its subcommands, which then work in any
  channel, so that an admin can set one.

### Who is who

| Level | Who passes |
| --- | --- |
| Everyone | every member of the server |
| Trusted | members with the server's trusted role, and moderators |
| Moderator | members with the server's moderator role, and admins |
| Admin | members with the server's admin role, or with the Manage Server permission |
| Developer | members with the role `TLE_DEVELOPER` names (by ID), and admins |
| Bot owner | the owner of the bot's application in the Discord Developer Portal, or the admins and developers of the team that owns it |

- The admin, moderator and trusted roles of a server are the ones chosen
  there with `/access staff-role`. A level with no role chosen falls back to
  `TLE_ADMIN`, `TLE_MODERATOR` or `TLE_TRUSTED`. A name there counts only while
  exactly one role has it: if several do, none of them gives the level, as
  anyone who can create roles could add one. Choose the roles in each server,
  so that a role someone names "Admin" gives nothing.
- Staff are moderators, developers, admins and the bot owner.
- Being the bot owner doesn't make you an admin, nor does being an admin make
  you the bot owner. The owner's commands concern every server the bot is in:
  `;meta kill`, `;meta guilds`, `;meta backup`, `;meta tasks`, `;cache …` and
  the club contests (`/kcpc contests add`, `settime`, `remove` and `sync`). They work
  in any channel, for the owner alone, except `;meta backup` and `;meta tasks`,
  which work only in the staff channel; the club contest commands also need the
  owner to be an admin of the server they are used in (Manage Server or the
  admin role).
- The bot finds its owners when it starts, so changes to the application's
  team take effect after a restart.
- `/help` with a command says who may use it, and where.

### What members see

- `/help` answers only the member who asked, and lists the commands they can
  use where they ask.
- `/link`, `/unlink`, `/notify` and `/handle identify`, and the server setup
  under `/access` and `/kcpc`, always answer privately on slash, wherever
  they are used, every message of the answer included.
- A member slash command outside the bot channels answers privately: Discord
  marks the answer "Only you can see this".
- `;` commands work in bot channels only, and most staff ones in the staff
  channel alone. A refused `;` command with a slash form says so: "Or use
  `/x` here: only you will see the answer."
- Members don't see staff commands in their slash lists. The staff trees
  with moderators' commands (`/_nogud`, `/_unregistervc`, `/roleupdate`) need
  Manage Messages to be seen, even if some of their commands are for admins,
  such as `/roleupdate auto` and `channel`, and the other staff trees
  (`/access`, `/kcpc`,
  `/starboard`, `/set_ratedvc_channel`, `/_updatestatus`) need Manage Server.
  Staff commands in members' groups, such as `;handle set`, have no slash
  form, and neither has `;cache`.
- A command that a member may not use gets no answer at all on `;`, as if it
  didn't exist, and a private "You can't use this command." on slash.
  Refusals never name a role or an ID, and never show members the staff
  channel.
- On `;`, refusals are deleted after 20 seconds, and cooldown notes once the
  command works again.
- Only the member who asked can turn the pages of a paged answer.
- A private answer that comes more than 15 minutes after its slash command is
  dropped, never posted for everyone to see.

### /access, for admins

```text
/access show                                  the settings, and what is wrong with them
/access bot-channels add #bot-commands        make a channel a bot channel (25 at most)
/access bot-channels remove #general          make it an ordinary channel again
/access staff-channel channel:#staff          set the staff channel; with no channel, clear it
/access role which:expert role:@Experts       choose the role the bot gives; with no role, the one named after it
/access staff-role level:admin role:@Admins   choose the admin, moderator or trusted role; with no role, the one in .env
/access limit command:duel register off:yes   limit a command in this server
/access reset command:duel register           clear a command's limits; all clears every limit
```

- Discord shows `/access` only to members with Manage Server, and its answers
  are private. Admins by role alone use `;access …` in the staff channel, or
  see the Integrations note below.
- `/access staff-role` needs the Manage Server permission as well as the admin
  level, so that an admin by role alone can't make another role an admin
  role. It refuses @everyone, a role an integration manages, and a role
  already chosen for another level. A role chosen for the trusted level is the
  one the bot gives; it warns if it can't give it.
- Until there is a staff channel, or once it is deleted, `;access`'s
  subcommands work in any channel. `;access` itself then only points to
  `/access show` and `/access staff-channel`, as its answer would be public.
- `/access show` lists the bot channels, the staff channel, the staff roles
  (chosen here, or from `.env`), the developer role, every limit, and the roles the bot gives (rank, ping and trusted), each with
  what is wrong with it and the fix. It warns about: no bot channel or staff
  channel; a staff channel that @everyone can read; channels that no longer
  exist; roles the bot gives that it can't give now; the bot lacking Manage
  Roles;
  a chosen staff role that was deleted or can't be read; for a level with no
  role chosen, `TLE_ADMIN`, `TLE_MODERATOR` or `TLE_TRUSTED` matching no role
  here, several, or @everyone (by the server's ID or by name), which never
  counts, and the same of `TLE_DEVELOPER`; `;ratedvc`'s channel outside the bot channels; and
  settings that aren't stored (under `--nodb`). It notes when
  `ALLOWED_GUILD_IDS` isn't set.

#### Limits

A limit tightens a command's rule in one server; it never loosens it.

```text
/access limit command:duel register off:yes   switch ;duel register off
/access limit command:gitgud where:bot-only   /gitgud in bot channels alone, slash too
/access limit command:plot who:trusted        the plot commands for trusted members
/access limit command:rank private:yes        /rank answers only the member who uses it
/access reset command:all                     clear every limit
```

- `who` (`trusted`, `moderator`, `developer` or `admin`): only those members,
  and admins, may use it.
- `where` (`bot`, `bot-only`, `staff` or `staff-only`): where it answers
  publicly. Elsewhere, its slash command answers privately, and the `-only`
  places refuse it there too.
- `private: yes`: its slash answers are always private, and its `;` form
  stops working. A command without a slash form refuses this.
- `off: yes`: the command is switched off in this server.
- `subcommands`: whether a limit on a group covers its subcommands. It does
  when you name the group, so `command:duel off:yes` switches off every duel
  command. A slash fallback, such as `clist show`, or a twin, such as
  `contests upcoming`, limits the group's own command alone, unless you add
  `subcommands:yes`.
- Each `/access limit` merges into the command's limit: the options you leave
  out stay as they are. Where several limits apply, members must pass every
  `who`, the strictest `where` wins, and `private` and `off` apply if any
  limit sets them.
- `/help`, `/access` and the bot owner's commands take no limits.
- Limits don't change members' slash lists, which are the same in every
  server. To hide a command there too, see the Integrations note below.

### /help

```text
/help                       the commands you can use here
/help command:clist future  how to use one command
;help gitgud                the same, for everyone in the channel to see
```

- `/help` lists the commands you can use where you ask, a page for each
  category, with the form that works there: `/x`, or `;x` alone. Only you see
  the answer, and only you can turn its pages.
- `/help` with a command shows what it does, how to type it, its options and
  examples, who may use it and where, what it does in this channel, and its
  cooldown. Admins also see its default rule and this server's limits on it.
- A group's help lists its subcommands, and marks those that work only
  elsewhere, such as "(bot channels only)".
- `;help` answers the whole channel, so it lists only the commands for
  everyone. For any other command it says "Use `/help x` for this command."
- As you type, `/help` suggests the commands you can use where you are.

### Integrations: staff slash commands for moderators

Discord shows a hidden slash command only to members with the permission it
needs: Manage Messages for the trees with moderators' commands, Manage Server
for the rest.
A moderator, developer or admin who has only the role doesn't see them, but
can use the `;` forms in the staff channel. To show them the slash commands
too, open
Server Settings → Integrations → the bot, choose the command, and add the
role. This changes only who sees the command: the access rules still decide
who may use it.

### Manage Server counts as admin

Members with the Manage Server permission are admins, whatever their roles,
for TLE's commands as well as KCPC's: they can use `/access`, `/starboard`,
`;handle grandfather` and every other admin command. Give Manage Server to
admins alone.

### When something is wrong

The rules fail closed:

- A command missing from the rule table is for the bot owner alone, in the
  staff channel, and the bot logs a warning when it starts.
- If a server's stored access settings can't be read, every command but
  `/access`, `/help` and the bot owner's is refused there until an admin uses
  `/access reset all`, which clears every limit and repairs them; then set the
  bot channels, the staff channel and the staff roles again, as their settings
  were lost too. Until then, as the roles the server chose are unknown, no role
  makes a member staff there: only members with Manage Server are admins. The
  log names the server. A stored limit that can't be read switches its command
  off, and a staff role that can't be read gives its level to nobody.
- If the bot can't read the access settings at all when it starts, such as
  when a row of the `access_settings` table in `user.db` holds settings that
  aren't text, every server refuses every command but `/access`, `/help` and
  the bot owner's, and no server's settings can be changed, so that nothing
  is written over settings that were never read. The log says why: the bot
  owner fixes or deletes the bad row in `user.db`, then restarts the bot.
- A row whose guild ID isn't one, which only editing `user.db` by hand makes,
  stops the bot as it upgrades a database from before Discord IDs were stored
  as integers, before that step changes anything. The error names the row:
  the bot owner fixes or deletes it, then starts the bot again, which finishes
  the upgrade. The copy made before the upgrade (see §6) has the file as it
  was.
- Under `--nodb`, the settings are kept in memory and lost when the bot stops;
  `/access` says so.

---

## 4 · Upgrading

After deploying the version with these access rules, do this once:

1. In the Discord Developer Portal, open the bot's application. Under Bot,
   turn off **Public Bot**, so that only you can add the bot to a server. If
   others look after the bot with you, add them to the application's team, as
   admins or developers: the bot owner's commands are for its owner and those
   team members alone. They can use the club contest commands only in servers
   where they are admins.
2. In `.env`, set `TLE_ADMIN`, `TLE_MODERATOR` and `TLE_TRUSTED` to role IDs,
   and `TLE_DEVELOPER` to the ID of a developer role, if you want one (see
   §5).
3. Optionally, set `ALLOWED_GUILD_IDS` to the club's servers (see §5).
4. Restart the bot (`docker compose up -d --build`). Then, in each server:

   ```text
   /access staff-channel channel:#staff
   /access bot-channels add #bot-commands
   /access staff-role level:admin role:@Admins
   /access staff-role level:moderator role:@Moderators
   /access staff-role level:trusted role:@Trusted
   /access show
   ```

   An admin who has the admin role but not Manage Server doesn't see
   `/access`: they can type `;access staff-channel #staff` in any channel,
   then `;access bot-channels add #bot-commands` in the staff channel.

Until then, no channel is a bot channel: slash commands answer only the member
who used them, and member `;` commands are refused with a note saying so.

What else changes:

- Members with Manage Server are admins for TLE's commands too.
- `;meta kill`, `;meta guilds`, `;cache` and the club contest commands are the
  bot owner's alone, no longer every admin's.
- Staff commands leave members' slash lists. Discord can take a minute to
  update them; until then, a command it still shows answers "This command has
  changed. Try again in a minute."
- The bot pings neither @everyone nor roles unless a message allows it, as
  contest reminders do for their role.
- Slash commands work in servers alone, and the bot installs in servers alone.

---

## 5 · Environment variables ( `.env` )

| Variable | Required | Example | Description |
|----------|----------|---------|-------------|
| `BOT_TOKEN` | ✅ | `MTEz…` | Discord bot token from the Dev Portal |
| `LOGGING_COG_CHANNEL_ID` | ✅ | `123456789012345678` | the log channel, for the bot's warnings and errors, with repeats summed up (see below) |
| `ALLOW_DUEL_SELF_REGISTER` | ❌ | `true` | let users self-register for duels |
| `ALLOWED_GUILD_IDS` | ❌ | `123456789012345678,234567890123456789` | the servers the bot may be used in, by ID; unset, any server (see below) |
| `TLE_ADMIN` | ❌ | `123456789012345678` | the admin role, by ID (recommended, see below) or name; unset, the role named `Admin` |
| `TLE_MODERATOR` | ❌ | `234567890123456789` | the moderator role, by ID (recommended) or name; unset, the role named `Moderator` |
| `TLE_TRUSTED` | ❌ | `345678901234567890` | the trusted role, by ID (recommended) or name; unset, the role named `Trusted` |
| `TLE_PURGATORY` | ❌ | `Purgatory` | the purgatory role, by ID or name; unset, the role named `Purgatory` |
| `TLE_DEVELOPER` | ❌ | `456789012345678901` | the developer role, by ID only; unset, there is none (see below) |
| `DISABLED_EXTENSIONS` | ❌ | `tle.duel,tle.graphs` | extensions, or families (`tle`, `kcpc`), to switch off |
| `KCPC_TIMEZONE` | ❌ | `Europe/London` | the club's time zone, for schedules and times admins type |
| `KCPC_DB_PATH` | ❌ | `data/db/kcpc.db` | where the KCPC database lives |
| `HTTP_USER_AGENT` | ❌ | `KCPC-bot (+https://…)` | User-Agent of KCPC's requests to other sites |
| `LUMA_CALENDAR_ID` | ❌ | `cal-…` | default Luma calendar (its ID), for servers that haven't set one |
| `ICPC_CONTEST_CODES` | ❌ | `UKIEPC,Northwestern-Europe-2027` | icpc.global contests to track, by abbreviation; icpc.global gives their dates, the bot owner sets their times (`/kcpc contests settime`) |
| `CLIST_USERNAME`, `CLIST_API_KEY` | ❌ | | clist.by username and API key; with both set, the bot also tracks CodeChef, LeetCode, TopCoder and the ICPC World Finals (see §1) |

Choose the staff roles in each server with `/access staff-role` (see §3):
`TLE_ADMIN`, `TLE_MODERATOR` and `TLE_TRUSTED` apply only where none is
chosen. Give them as role IDs: a name matches a role of that name in every
server the bot is in, whoever made it, and counts only while exactly one role
has it. The bot warns at startup of each one given by name, and of each
server where several roles share the name. Once a server has chosen them,
don't go back to a bot from before `/access staff-role`: it can't read that
server's settings, and a reset there, by anyone it counts as an admin, loses
the choice.
To copy a role's ID, turn on Developer Mode in Discord (User Settings →
Advanced), then right-click the role under Server Settings → Roles.
`TLE_DEVELOPER` takes an ID only; a name is ignored, with a warning when the
bot starts. Members with the developer role can use the developer commands,
`;kcpc status` and `;meta git`, in the staff channel, which admins can use
too; with no developer role, only admins can. §3 says what each role may do;
`/access show` warns when a role setting matches no role in the server,
several, or @everyone, which never counts: don't give the server's ID as a
role's.

`ALLOWED_GUILD_IDS` keeps the bot to the servers it lists, by ID (with
Developer Mode on, right-click a server's icon to copy its ID). The bot
doesn't start if an item isn't an ID. In any other server, its commands are
refused: `;` commands get no reply, and slash commands a short private notice.
If the bot is added to a server that isn't listed, it leaves at once, with a
warning in the log. When it starts, it only logs the servers it is already in
that aren't listed, and stays in them, so a mistyped ID can't make it leave
yours.
In those servers it does no background work either: no reminders, rank
updates or rank roles, starboard reposts or KCPC posts. Their settings are
kept, so it all starts again if you list the server and restart the bot. A
rated virtual contest already running there finishes, and the bot still notes
members joining and leaving, and removes the starboard repost of a deleted
message. Also turn off Public Bot in the Discord Developer Portal (under Bot),
so that only you can add the bot to a server.

Feel free to add any extra variables your cogs consume; Compose passes
every key in `.env` to the container. Run without Docker, the bot reads
`.env` itself; variables already set in the environment take precedence.

Run without Docker, also install the Noto CJK font, which the Docker image
has. The bot reads it from
`/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc`, where Debian and
Ubuntu's `fonts-noto-cjk` puts it; on another Linux, put that file there. The
plots of gitgud, duel and rated virtual contest ratings write member names in
it. Without it they use matplotlib's default font, which shows Chinese,
Japanese and Korean letters as boxes, and the bot warns of it in the log
channel when it starts. Where that folder can't be written, as on macOS, the
plots keep the default font and the warning stays.

### The log channel

The bot posts its warnings and errors, TLE's and KCPC's, in the channel that
`LOGGING_COG_CHANNEL_ID` names, without pinging anyone. Everything from INFO
up also goes to the console, which `docker compose logs` shows, and to the
log file, `data/logs/tle.log`. The bot starts a new log file at midnight UTC
and keeps those of the 3 days before; older ones are deleted.

- **Repeats.** A warning that repeats one posted lately, give or take the
  numbers in it, such as a contest ID, is held. The first is posted in full,
  then the repeats are summed up, each summary in one message with the last
  repeat: every hour for a flood, and further apart for rarer repeats, up to
  once a day. A warning not seen for 24 hours is posted in full again. A bug
  in a command is told apart by its real error, not by discord.py's wrapper
  around it: errors repeat each other only when their real errors are of the
  same type and raised from the same line. So a new bug is posted in full,
  with its traceback, even while another bug in the same command repeats.
- **Codeforces outages.** The bot tries each request to Codeforces 3 times,
  and its jobs try again later, so a short outage posts nothing. Nor does a
  `/handle identify` during which Codeforces fails: the member is told to
  try again. An outage that lasts 15 minutes posts one
  line. If it goes on, KCPC can add one for its problem list (below), and a
  rated virtual contest that can't finish gets one an hour after its end. A
  refusal that the bot doesn't expect is posted, as it can mean that
  Codeforces has changed its rules. A bug is still posted, with its
  traceback.
- **KCPC.** KCPC reads Codeforces through TLE, as above. It reads the other
  sites (AtCoder, AtCoder Problems at kenkoooo.com, clist.by, icpc.global
  and Luma) through its own HTTP client, which tries each request 3 times.
  When a request to one of these sites fails, the client posts a line at
  once, then at most one an hour for that site while the failures go on,
  so even a short outage of those sites posts a line. A site that answers
  "too many requests" (HTTP 429) is left alone for as long as it asks, at
  most 15 minutes, with a warning if it asked for longer. A request that
  would wait more than a minute for that fails at once, telling the member
  when to try again. A request also fails at once, without another try, if
  its answer is too large to be a real one (over 2 MiB; 8 MiB from Luma
  and 32 MiB from AtCoder Problems), or if the site redirects it anywhere
  but to one of these sites or codeforces.com, over HTTPS, at a public
  address. The bot doesn't connect to a site whose name leads to a private
  address. The jobs that read a list, of problems, contests or workshops,
  also warn once, at their 3rd failure in a row: a problem list about an
  hour in, Codeforces' too, the workshop calendar about 20 minutes in, and
  each contest list on its own, so the four from clist.by warn apart. The
  refresh of members' ratings, every 6 hours, warns at its first run that
  can't reach a site other than Codeforces, even in a short outage, then
  at most once a day; it leaves Codeforces' failures to TLE.
- **A channel the bot can't post in**, deleted or closed to it, is tried
  again every 10 minutes. The next post says how many records it couldn't
  post; the log file has them. A warning or error whose own post failed,
  rather than a summary of its repeats, is posted in full when it comes
  again.

---

## 6 · Data folder

`docker compose` mounts `./data` into the container. It holds:

- `db/user.db`: TLE's server data, such as members' Codeforces handles (those
  linked with `/link codeforces` too), duels, reminder settings, starboards
  and each server's access settings (its bot channels, staff channel and
  limits). Before each upgrade of its database the bot copies it to
  `user.db.v<N>.bak`, next to it. The upgrade that stores Discord IDs as
  integers leaves out a row whose ID isn't one, which only editing the file by
  hand makes, and logs it; the copy made before that upgrade still has it. A
  server's access settings are the exception: such a row stops the upgrade
  instead (see §3).
- `db/kcpc.db`: each server's KCPC settings, the workshops and contests the
  bot has read (and the contests and times the bot owner has set), members'
  AtCoder links and the links waiting to be verified, the ratings last read for
  `/profile` and `/rank`, each server's weekly problems and queue and its
  algorithms of the month, when results posts started and the contests whose
  results the bot has worked on since (members' rating changes, and the
  AtCoder ratings it compares them with),
  the progress of KCPC's scheduled jobs, and the delivery ledger, which
  records KCPC's automatic posts so that none goes out twice. Before each
  upgrade of its database the bot copies it to `kcpc.db.v<N>.bak`, next to
  it. If you set `KCPC_DB_PATH`, these files are there instead, with the
  `backups` folder of its daily copies; under Docker, keep that path inside
  `data/`, or they are lost when the container is recreated.
- `db/backups/`: the daily copies of `user.db` and `kcpc.db` (see below).
- `db/cache.db`: TLE's Codeforces cache. The bot refills most of it by itself.
  Every hour it takes the problems of finished contests from Codeforces'
  problem list, and downloads the standings once for each new contest that
  the list leaves incomplete (one held alongside another, such as each
  division of a Div. 1/Div. 2 round, or one that the list misses), in the 14
  days after the contest. The bot owner refills the rest: the rating changes
  with `;cache ratingchanges all`, and the problems of older contests that
  the list leaves incomplete with `;cache problemsets all`, which takes a
  while. `;cache ratingchanges` replaces a contest's stored rating changes
  only when new ones arrive, so a Codeforces failure keeps them:
  `;cache ratingchanges <id>` replies with the failure, and `all` goes on to
  the next contest.
- `misc/contest_writers.json`: an optional list of contest writers, made with
  `extra/scrape_cf_contest_writers.py`.
- `temp/`: images the bot is drawing.
- `logs/`: the log files (see the log channel above). Before this version
  they were in `logs/` next to the code, inside the container under Docker;
  run without Docker, that folder can be deleted once its files aren't
  needed.

Only `db/cache.db` (then refill it as above), `temp/` and the files in
`logs/` are safe to delete; delete the `temp/` and `logs/` folders themselves
only while the bot is stopped.
Keep the rest: losing `kcpc.db` loses every server's KCPC setup, members'
AtCoder links and the record of what was posted, so reminders could go out
again.

Only the account the bot runs as can use the data folder: the bot makes its
folders 0700 and the databases, the files SQLite keeps beside them and the log
files 0600 as it starts, and creates every new file that way. Under Docker
that account is `botuser` (UID 1000). A file or folder whose mode the bot
can't change, as one owned by another account, is left as it is, and the bot
posts a warning in the log channel naming it; give it to the bot's account
(`chown`) to fix that. If the bot can't create `data/logs` or its log file, as
when `data/` itself belongs to another account, it logs only to the console and
says so in the log channel.

### Backups

Every day the bot copies `user.db` and `kcpc.db` into `db/backups/`, as
`<database>.<time>.bak`, with the time in UTC: `user.db.20261201T120000Z.bak`,
say. The first copies come when the bot first connects to Discord, and then
one a day, at the same hour; a copy made with `;meta backup` counts as that
day's. The bot copies with SQLite's backup call, so it keeps running
meanwhile, and checks each copy before giving it that name. It keeps the 7
newest copies of each database, and the last copy of each of the 7 latest
days, so copies made with `;meta backup` never push out a week of daily ones;
it deletes the others. It doesn't copy `cache.db`, which it refills.

- The bot owner's `;meta backup` copies both databases now, and names each
  copy.
- `/kcpc status` shows when each database was last copied, and marks a copy
  more than 26 hours old as late.
- A copy that fails, or is late, posts one warning in the log channel, until a
  copy works again.
- Only the bot's user can read the copies, the `.v<N>.bak` copies made before
  upgrades and the `backups` folder. Under Docker, that user is `botuser`
  (UID 1000).
- The copies are on the same disk as the databases, so a failed disk takes
  both. Copy `data/db/backups` to another machine too.

A copy made by hand while the bot runs can miss recent writes: the databases
use WAL mode, so these can still be in the `-wal` file next to each one. Use
`;meta backup`, or stop the bot (`docker compose stop`) before copying.

### Restoring a database

Restoring puts a copy in place of its database. Whatever changed since the copy
was made is lost.

1. Stop the bot: `docker compose stop`.
2. Restore the copy. Its name says which database it replaces:

   ```bash
   docker compose run --rm tle python -m tle.restore data/db/backups/user.db.20261201T120000Z.bak
   ```

3. Start the bot: `docker compose start`.

The command checks the copy first, and changes nothing if the copy is
damaged. It keeps the database it replaces next to it, as
`user.db.replaced-<time>`, with that database's `-wal` and `-shm` files; the
restored database must never meet those, as SQLite would apply them to it. Never
restore while the bot runs: it would go on writing to the database it had
open. Without Docker, run `python -m tle.restore` from the bot's folder, as
the bot's user.

### Going back to an older version

An older version of the bot can't use a database that a newer version has
upgraded. Recent versions refuse it, and the log names the file and both
versions: for `user.db` and `cache.db` the bot stops, and for `kcpc.db` KCPC
stays off. So, to go back to an older version, restore the databases as they
were before the upgrade:

1. Stop the bot: `docker compose stop`.
2. Before checking out the older version, which may not have `tle.restore`,
   restore each database that the upgrade changed (see above). Use the copy
   the upgrade made, `<database>.v<N>.bak`, where `<N>` is the version before
   the upgrade (the log then said "Backed up … (schema version N)"), or a
   daily copy from before the upgrade. Whatever changed since that copy is
   lost. `cache.db` has no copies: delete `data/db/cache.db` instead. The older
   version makes a new one, which fills up again as described above.
3. Check out the older version.
4. Rebuild and start the bot: `docker compose up -d --build`.

---

## 7 · Local development (optional)

You can hack on the code without touching your system Python:

```bash
# live-reload dev run (blocks & shows logs)
docker compose up --build
```

Lint & format (Ruff):

```bash
docker run --rm -v $PWD:/app -w /app python:3.11-slim \
       sh -c "pip install ruff && ruff check . && ruff format --check ."
```

---

## 8 · Repository layout

```sh
.
├─ Dockerfile              # 2-stage image, installs native cairo stack
├─ compose.yaml            # single-service compose file
├─ requirements.txt        # runtime Python deps (no pins)
├─ .env.example            # template for your secrets
├─ data/                   # databases & caches, see §6 (git-ignored)
├─ tle/ …                  # bot source code
└─ extra/ fonts.conf …     # helper resources
```

---

## 9 · Contributing

Pull requests are welcome!  
Before opening a PR, please

1. run `ruff check --fix .` (auto-formats touched lines),
2. keep commits focused; large refactors in a separate PR.

---

## 10 · License

MIT ― see `LICENSE`.
