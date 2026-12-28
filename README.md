# hermes-gmail

A Gmail platform plugin for [Hermes Agent](https://github.com/NousResearch/hermes-agent). Your agent gets a mailbox of its own.
When somebody on your list writes to it, the mail becomes one agent turn, and the final answer goes back as one reply in the same thread.
Mail from anybody else is ignored: its text isn't read, no model runs, and nothing is sent.

## Built for a mailbox anybody can write to

An agent with a mail address gets mail from strangers, and a sender's name and address are easy to fake. So the rules that matter are plain code, not a request to the model:

- **Your list decides.** Exact addresses, whole domains, or both. Nobody else gets in, whatever the rest of the gateway allows.
- **A sender has to prove it.** The mail needs a valid DKIM signature of the sender's own domain, as Gmail itself recorded it, unless you relax that. A copied name or a signature of some other domain isn't enough.
- **Strangers cost nothing.** Only the headers of a new mail are fetched. Text and attachments follow once the sender passed. For everybody else no model runs and nothing is sent.
- **The model can't choose who gets mail.** It writes the text, and the plugin sends it: to the sender, and with `reply_to: all` to people on your list who were in To or Cc. `Reply-To` is ignored.
- **Skill edits are off by default.** Mail can search the web, look at its pictures and read installed skills. You choose which other tools, scripts and commands it can use. Approval prompts are answered with no, and `/commands` in a mail are just text.
- **Mail can write to memory by default.** You can keep a sender's mail out of memory, start them without the agent's own context, or both. See [What a sender gets](#what-a-sender-gets).
- **Conversations stay apart.** Every sender and thread has a session of its own.
- **Hermes keeps the Gmail sign-in.** The plugin never sees a Gmail token. For push, choose a second Hermes sign-in or a dedicated Pub/Sub service account. There is no public port and no webhook.
- **A typo stops the channel** instead of quietly opening it: an unknown or empty setting is an error.

No filter makes a model immune to what it reads. [SECURITY.md](SECURITY.md) says what is checked, in which order, and what is left to you.

## What you get

- **At most one reply per mail**, also after a crash, a restart or a lost connection, with [one exception](#one-reply).
- **Every approved mail gets an answer.** When the model fails or stays silent, a fixed text of yours goes out instead.
- **Reply or reply all**, for everybody or per sender.
- **Seconds, not minutes**: Gmail wakes the gateway through Pub/Sub. Polling works too.
- **Tables and links that read well on a phone**, with a plain-text version of the same answer.

It uses the Gmail API and the Hermes plugin SDK (`hermes_sdk`), so it needs Hermes 1.1.0 or later. Tested against Hermes 1.1.0, 1.1.1 and 1.1.2 on Python 3.14.

## Set up

Give the agent a mailbox of its own. Never use your personal one: the agent answers from it.

> **Do you use several profiles or `ignore_rules`?** Start the gateway in `default`. Set up the mailbox in a named profile with
> `hermes -p <profile>` and the files in `~/.hermes/profiles/<profile>/`. Mail can still run in `default`. See [Several profiles](#several-profiles).

1. **Google Cloud project.** In the [Cloud console](https://console.cloud.google.com/), create or choose a project and enable the
   [Gmail API](https://console.cloud.google.com/apis/library/gmail.googleapis.com).
2. **Consent screen**, under [Google Auth Platform](https://console.cloud.google.com/auth/overview). Choose *Internal* if the mailbox belongs to your Google Workspace. Otherwise
   choose *External* and publish the app: while it is in *Testing*, Google ends every sign-in after 7 days. Google then warns at the sign-in that it hasn't verified the app. It is your own app, so
   you can go on.
3. **OAuth client.** Under [Clients](https://console.cloud.google.com/auth/clients), create one of type *Desktop app*. Copy its client ID and client secret.
4. **Install and enable.** The installer asks for the client ID and the secret and saves them in `~/.hermes/.env`, as `GMAIL_OAUTH_CLIENT_ID` and `GMAIL_OAUTH_CLIENT_SECRET`.

   ```sh
   hermes plugins install aiordanescu/hermes-gmail/gmail
   hermes plugins enable gmail-platform
   ```

   Leave the optional `GMAIL_PUBSUB_SERVICE_ACCOUNT_JSON` prompt blank for now. Hermes may list it as required. Polling and OAuth push work without it.

5. **Sign in** as the agent's mailbox. Tick every permission Google shows: Hermes doesn't save a sign-in that lacks one.

   ```sh
   hermes auth add gmail-platform:gmail
   ```

6. **Settings** in `~/.hermes/config.yaml`, then restart the gateway with `hermes gateway restart`:

   ```yaml
   platforms:
     gmail:
       enabled: true
       extra:
         address: agent@example.com
         allow_from: [alice@example.com, bob@example.org]
   ```

`hermes gmail check` lists everything that is still wrong, with the command that repairs it. Mail that arrived before the first start is never answered.

In a gateway with one profile, Hermes also takes `GMAIL_OAUTH_CLIENT_ID` and `GMAIL_OAUTH_CLIENT_SECRET` from the environment the gateway was started with, if `.env` doesn't have them. That is its rule for the declared
variables of every plugin.

The sign-in may read mail (`gmail.readonly`) and send it (`gmail.send`). It can't change or delete any. `hermes auth status`, `refresh` and `logout`, each with `gmail-platform:gmail`, show,
renew and remove it. If you signed in with the wrong mailbox, sign in again and restart the gateway.

**On a server without a browser**, add `--no-browser` and open the printed address on your own computer. At the end Google sends your browser to `127.0.0.1`, which is the server, so do one of these:

- Run the `ssh -N -L ...` command that Hermes prints on your own computer, before you open the address.
- Or let that last page fail to load, copy its whole address and paste it into the terminal where Hermes waits.

### Push

For a step-by-step setup, see [Google Cloud setup for Gmail push](docs/google-cloud-push.md).
It covers a new mailbox, moving an existing subscription to a service account and testing delivery without sending mail.

By default the plugin polls every five minutes. With push, Gmail tells the gateway about new mail within seconds.
For this setup, choose the project that owns the Gmail OAuth client in the Cloud console.

1. Enable the [Pub/Sub API](https://console.cloud.google.com/apis/library/pubsub.googleapis.com).
2. Create a [topic](https://console.cloud.google.com/cloudpubsub/topic/list), `gmail-events`, without a default subscription.
3. In the permissions of the topic, give `gmail-api-push@system.gserviceaccount.com` the role *Pub/Sub Publisher*. That is how Gmail announces mail.
4. Create a [subscription](https://console.cloud.google.com/cloudpubsub/subscription/list) to it, `hermes-gmail`, with delivery type *Pull* and no expiration.

Add the two resource names under `platforms.gmail.extra` in the mailbox profile:

```yaml
      extra:
        watch_topic: projects/example-project/topics/gmail-events
        subscription: projects/example-project/subscriptions/hermes-gmail
```

Give the subscriber **Pub/Sub Subscriber** on this subscription only. That grants
[`pubsub.subscriptions.consume`](https://cloud.google.com/pubsub/docs/access-control) for pull and acknowledgement.
Optional `pubsub.subscriptions.get` (for example, **Pub/Sub Viewer** on this subscription) lets the plugin compare the topic with
`watch_topic`. If they differ it refuses to pull. Without that permission it can still pull, so verify the topic yourself.
Use a dedicated subscription per mailbox. Reading a notification takes it away from other consumers.

#### User OAuth (default)

Run `hermes auth add gmail-platform:pubsub` in the mailbox profile. This may be a different Google account from the mailbox.
The OAuth scope covers all Pub/Sub resources the account can reach. Limit the account's roles accordingly.
Existing OAuth and polling configurations need no changes in 2.2.0. A stored key alone never switches on service account access.

#### Service account (optional since 2.2.0)

For unattended push, [create a dedicated subscriber and grant access in Google Cloud](docs/google-cloud-push.md#2-create-the-subscriber).
It needs no Publisher role, Gmail access,
domain-wide delegation or project-wide role. Keep the Gmail sign-in, including for watch renewal. Skip the Pub/Sub sign-in.

1. In the **mailbox profile's** `.env`, set `GMAIL_PUBSUB_SERVICE_ACCOUNT_JSON` to the complete Google service account key JSON
   on one line, enclosed in single quotes. Keep the literal `\n` escapes inside `private_key`. A path will fail. Protect this file and its backups.
2. Pin the exact JSON in the same profile's `platforms.gmail.extra`. Compute SHA-256 over the UTF-8 JSON inside the quotes,
   without a trailing newline. For example, if you used `jq -c .` to compact the original Google download, use
   `jq -cj . < service-account.json | shasum -a 256` and copy the first field. Do not put the key in `config.yaml`.

   ```yaml
         pubsub_auth: service_account
         pubsub_key_sha256: "<64 lowercase hex digits>"
   ```

3. Restart the gateway. Run `hermes gmail check` and `hermes gmail status` for that profile. To rotate the key, replace the secret
   and its digest together, restart, verify delivery and retire the old key. To switch back, remove both settings and use the Pub/Sub OAuth sign-in.

Hermes can supply a process value for a declared secret in a single profile. The digest prevents any other key from being used,
including one with the same account name. Never export the key in the gateway environment. Changes to the JSON formatting also change the digest.

`check` compares the topic where permitted. In service account mode it also calls
[`testIamPermissions`](https://cloud.google.com/pubsub/docs/reference/rest/v1/projects.subscriptions/testIamPermissions)
without taking messages. An empty result can mean a missing subscription or missing access. This check is advisory.
`status` reports the gateway's last result. `streaming_unchecked` means it can pull but couldn't compare the topic.
A missing or rejected key never selects another login. If Google rejects a signed request with HTTP 401,
the receiver discards the signature and signs again after one minute.

A notification only wakes the gateway. New mail comes from Gmail's history. The plugin renews Gmail's watch daily and keeps polling
every 15 minutes by default, including when push fails. Set `poll_interval_seconds` to change that interval.

### Coming from 2.0.0

Stop the gateway and update the plugin in every profile that has it. Before restarting, check [Tools](#tools) in the mailbox profile.

- Move listed scripts out of skill folders, including `skills.create_dir` and `skills.external_dirs`. Update the paths in `tools.scripts` and `tools.commands`. A link inside a skill folder won't do.
- If you want a sender's mail to change skills, add `skill_manage` to that sender's `tools.allow` and leave memory writes on. Otherwise leave it out.

Run `hermes gmail check` in the mailbox profile, then start the gateway.

### Coming from 1.x

Version 2 no longer reads credential files or Google's Application Default Credentials. Use Hermes sign-ins or the optional Pub/Sub setup above.

If you have more than one profile, for example for `ignore_rules`, the mailbox has to leave `default`. Do the steps below together with [the move](#move-a-mailbox-to-another-profile): the client, the
sign-ins and the settings go into the new profile.

1. Stop the gateway, then update the plugin: `hermes plugins update gmail-platform`.
2. Put the client ID and the client secret into `~/.hermes/.env` as `GMAIL_OAUTH_CLIENT_ID` and `GMAIL_OAUTH_CLIENT_SECRET`. You can use the OAuth client you have, if its type is *Desktop app*: both
   are in its JSON file.
3. Run `hermes auth add gmail-platform:gmail` and, for OAuth push, `hermes auth add gmail-platform:pubsub`.
4. Remove `token_file`, `client_secret_file` and `pubsub_credentials` from `config.yaml`. The plugin refuses to start while one of them is there.
5. Follow [Coming from 2.0.0](#coming-from-200) for scripts and skill edits, then run `hermes gmail check` and start the gateway.

Update the plugin in every profile that has it, for example `hermes -p mail-clean plugins update gmail-platform`.

New in the tool rules: `vision_analyze` opens only the pictures of the mail, web addresses and new screenshots of the browser. If your agent needs other files, see `local_files` under [Tools](#tools).

The plugin keeps its store, so it answers nothing twice, and it answers mail that came in meanwhile. The old files stay where they are. Delete them if nothing else uses them.

## Who may write

| Setting | Meaning |
| --- | --- |
| `allow_from` | Exact addresses. `alice+x@example.com` is not `alice@example.com` |
| `allowed_domains` | Exact domains. `example.com` admits everybody there, but nobody at `mail.example.com` |

At least one of them must have an entry. There are no wildcards. Hermes has a second gate of its own, behind the plugin's. It reads `allow_from` as well, but it doesn't know
domains. So when you use `allowed_domains`, also set `GMAIL_ALLOW_ALL_USERS=true` in the `.env` of the profile with the mailbox. That opens Hermes's gate for this
platform only. The plugin's two lists still decide, and nothing can switch them off. If you use `GMAIL_ALLOWED_USERS` or `GATEWAY_ALLOWED_USERS`, those win over
`allow_from` in Hermes's gate, so they must contain the same addresses.

Being on a list isn't enough. The mail must have exactly one sender, an envelope sender equal to it, and a DKIM signature of the sender's own domain
that Gmail found valid. Newsletters, automatic replies, bounces, list mail, spam and the agent's own mail are ignored. [SECURITY.md](SECURITY.md) has the
details. Domains that don't sign their mail are refused, unless you set `accept_spf_only`; read there why that is weaker.

## Settings

All under `platforms.gmail.extra`. An unknown key is an error, so a typo can't weaken anything unnoticed.

| Key | Default | Meaning |
| --- | --- | --- |
| `address` | required | The agent's mailbox. Must be the one you signed in with |
| `allow_from`, `allowed_domains` | | See above |
| `watch_topic`, `subscription` | none | See [Push](#push) |
| `pubsub_auth` | `oauth` | Use `service_account` for a dedicated [Google Cloud subscriber](docs/google-cloud-push.md). Gmail still uses OAuth. |
| `pubsub_key_sha256` | none | Required for service account push. SHA-256 of the exact JSON in the profile secret, as 64 lowercase hex digits. |
| `poll_interval_seconds` | 900 with push, 300 without | How often to look without a notification |
| `max_concurrency` | 2 | Mails worked on at once. Mails of one thread always wait for each other |
| `turn_timeout_minutes` | 60 | After this the turn is stopped and the fallback text is sent |
| `max_message_age_hours` | 48 | Mail that is already older when the plugin first sees it isn't answered, for example after a long outage |
| `max_attachments`, `max_attachment_bytes` | 10, 10 MiB | Images up to these limits are shown to the model, if `tools.allow` has `vision_analyze`. Other files are only named |
| `instructions` | none | Text for the agent with every mail |
| `ignore_rules`, `no_memory_writes` | `false` | See [What a sender gets](#what-a-sender-gets) |
| `reply_to` | `sender` | Who gets the reply: `sender`, or `all`. See [Reply or reply all](#reply-or-reply-all) |
| `senders` | none | Per address or `@domain`: `name`, `instructions`, `fallback`, `tools`, `ignore_rules`, `no_memory_writes`, `reply_to` |
| `fallback` | a neutral English sentence | Text per language for when no answer came |
| `languages`, `default_language` | none, `en` | A pattern per language, to choose the fallback text |
| `tools` | reading tools only | See [Tools](#tools) |
| `authserv_id`, `accept_spf_only` | `mx.google.com`, `false` | See [SECURITY.md](SECURITY.md) |

```yaml
        senders:
          bob@example.org:
            name: Bob
            fallback: {en: "I can't help with that. Please ask Alice.", de: "Das kann ich nicht. Bitte frag Alice."}
        fallback: {en: "Sorry, I can't help with this right now.", de: "Das geht gerade leider nicht."}
        languages: {de: '\b(?:hallo|danke|bitte|ich|nicht)\b'}
```

### Reply or reply all

With `reply_to: all`, everybody in To and Cc of a mail who is in `allow_from` or `allowed_domains` gets a copy of the reply. Anybody else is left out, so a Cc can't make
the agent write to strangers. The agent is told that others read its answer. There are no copies unless the exact `address` of the mailbox is in To or Cc, so not when the agent was in
Bcc or was written to under an alias, and never more than 50. A To or Cc
that can't be read gives no copies either; the log says so.

The setting goes by who writes, not by who reads. A `reply_to` in `senders` wins for mail of that sender, and like all entries an address replaces the one of its `@domain`: repeat
`reply_to` there. People who get a copy see what the agent wrote for the sender, with whatever it knows from its memory, also when they have `ignore_rules` themselves. If that is too
much for a sender, leave that one at `sender`.

Somebody who answers a copy starts a session of their own. So that the agent knows what they mean, quoted copies of its answers stay in the text of all mail once `all` is set anywhere.

With `allowed_domains`, every address of the domain can get a copy, including a group with members outside. List the people in `allow_from` if you have such groups.

### What a sender gets

| Switch | What it does |
| --- | --- |
| `ignore_rules` | The session starts without the agent's own context, like `hermes chat --ignore-rules`: none of its `SOUL.md`, memory or recall |
| `no_memory_writes` | Blocks memory writes and skill edits during the turn and the review afterwards, even if you listed `skill_manage` |

Set them for everybody at the top level, or for one address or one `@domain` in `senders`. The entry for a sender wins.

`no_memory_writes` covers what Hermes itself writes. A memory provider that records every turn on its own can't be stopped from here: turn that off in the provider, or run these
senders in a clean profile without one. A tool of an MCP server that saves something runs only if `tools.allow` names it.

```yaml
        ignore_rules: true            # everybody else
        no_memory_writes: true
        senders:
          alice@example.com: {ignore_rules: false, no_memory_writes: false}     # the owner
```

`ignore_rules` needs a second, clean profile, because Hermes has no such switch for a single chat. See [Several profiles](#several-profiles).

### Several profiles

**Start the gateway with `hermes -p default gateway run` and put the mailbox in a named profile.** If you run the gateway as a service, it must belong to `default` too.
Once the gateway opens a second profile, Hermes 1.1.2 and older can't renew the Google sign-in of the profile that started it. Hermes usually serves all profiles together (`gateway.multiplex_profiles`). Even if it serves just one, its web server can open another.

The plugin refuses a mailbox in `default` with multiplexing on, or in a named profile with `gateway.standalone: true`. The SDK can't tell the plugin which profile started the gateway.
If you start it in the mailbox profile, mail can still stop at the first renewal.

These two setups work, and the tests run both in a real gateway. In both, mail of senders with `ignore_rules` runs in the chat `agent@example.com/clean` and everybody else's in `agent@example.com`. A chat without a
route runs in the profile that has the mailbox. Put the routes in the `config.yaml` of `default`. A top-level `profile_routes` list wins over `gateway.profile_routes`.
Restart the gateway after edits. The plugin takes the routes when it connects. `check` reads the file as it is now.

**1. Your usual agent answers, and `ignore_rules` senders get a clean one.** The mailbox is in the clean profile, and one route sends ordinary mail to `default`:

```sh
hermes profile create mail-clean
hermes -p mail-clean plugins install aiordanescu/hermes-gmail/gmail
hermes -p mail-clean plugins enable gmail-platform
hermes -p mail-clean auth add gmail-platform:gmail
```

```yaml
gateway:
  multiplex_profiles: true
  profile_routes:
    - {name: gmail, platform: gmail, chat_id: agent@example.com, bot_profile: mail-clean, profile: default}
```

**2. Mail has an agent of its own.** The mailbox is in a profile `mail`, and one route sends the others to `mail-clean`. The commands are the same, for both profiles; only `mail` needs the sign-in.

```yaml
gateway:
  multiplex_profiles: true
  profile_routes:
    - {name: gmail-clean, platform: gmail, chat_id: agent@example.com/clean, bot_profile: mail, profile: mail-clean}
```

Without `ignore_rules` one route is enough to run all mail in `default`: the one of the first setup, with the profile of your mailbox as `bot_profile`.

What goes where:

- **The profile with the mailbox** has the Gmail settings, the `GMAIL_*` lines in its `.env` and the sign-ins. Run the commands for this profile, for example `hermes -p mail-clean gmail check`.
- **Every profile that runs mail** needs the plugin installed and enabled, including `default` if it runs mail. The plugin guards the tools there. SOUL, memory, model, `platform_toolsets.gmail` and skills are those of the
  profile that runs the mail.
- **The clean profile** has a context of its own, and that is what these senders get. Hermes writes a standard `SOUL.md` into a new profile, so edit it, and switch its memory off:

  ```yaml
  memory: {memory_enabled: false, user_profile_enabled: false}
  ```

- **`plugins.isolation: host`** doesn't go together with a route: the plugin would be in one process and the turn in another. Leave it at `in_process` in the profile with the mailbox and in those that run its mail.

With `ignore_rules`, the plugin refuses to connect unless the routes keep clean mail apart from ordinary mail. Without it, no route is required.
A target profile without the plugin enabled or a Gmail route for a thread or guild also stops the connection. A turn in the wrong profile stops before the model sees it.
If `check` finds a different plugin version in a target profile, it prints a note. Mail still goes through.

#### Move a mailbox to another profile

For the first setup, move the mailbox and its data together.

1. Stop the gateway. Create the profile and install the plugin as above. In `default` the plugin stays enabled.
2. Move `platforms.gmail` from `~/.hermes/config.yaml` to `~/.hermes/profiles/mail-clean/config.yaml`, and the `GMAIL_*` lines from `~/.hermes/.env` to the `.env` there. Replace the route.
   Keep the `platforms.gmail.channel_overrides` entry for `agent@example.com` in `default` for ordinary mail. It does not cover `ignore_rules` senders.
   In `mail-clean`, add [a separate entry](#a-model-of-its-own) for `agent@example.com/clean`. Without its entry, each chat uses its profile's default model.
3. Move the data, before the gateway starts with the new settings. Take the whole folder: next to `gmail.db` there can be two files that belong to it.

   ```sh
   mkdir -p ~/.hermes/profiles/mail-clean/plugin-data
   mv ~/.hermes/plugin-data/gmail-platform ~/.hermes/profiles/mail-clean/plugin-data/
   ```

   Without the store, the first start skips mail that arrived during the move. Replacing the new store with the old one later can send a second reply to mail answered in between.
   `check` reads the mailbox name in each profile's Gmail store and warns if it finds the same mailbox elsewhere.

4. Sign in there (`hermes -p mail-clean auth add ...`). If `default` had a sign-in, remove it: `hermes auth logout gmail-platform:gmail`.
5. Run `hermes -p mail-clean gmail check` and start the gateway.

Conversations belong to the profile that ran them. In this setup ordinary mail still runs in `default`, so its conversations go on. In a new profile they begin anew.

### A model of its own

Set the model for each chat in the profile that runs it. The entry for `agent@example.com` covers ordinary mail only.
Mail from `ignore_rules` senders runs in `agent@example.com/clean`. Without its own entry, it uses the clean profile's default model.

Put each entry below in the matching profile's `config.yaml`.

```yaml
platforms:
  gmail:
    channel_overrides:
      agent@example.com: {provider: my-local-server, model: my-model}        # ordinary mail
      agent@example.com/clean: {provider: my-local-server, model: my-model}  # ignore_rules
agent:
  reasoning_overrides:
    my-model: high      # applies to this model everywhere
```

When that model fails, Hermes goes on with its `fallback_providers` as in any other channel.

### Tools

Hermes gives a platform nearly every tool unless you list its toolsets. List them, and add `no_mcp` to leave out MCP servers:

```yaml
platform_toolsets:
  gmail: [web, browser, terminal, skills, no_mcp]
```

On top of that, the plugin refuses every tool call that `tools` doesn't allow:

```yaml
        tools:
          allow: [web_search, web_extract, skill_view, browser_exec, terminal]
          commands: [date]
          scripts:
            - {path: $HERMES_HOME/scripts/search.py, request_id_flag: --request-id}
          browser_blocked_hosts: [mail.google.com, accounts.google.com]
```

`vision_analyze` and `video_analyze` can open any file that Hermes can read. For mail they are held to the mail's own pictures, web addresses and screenshots that `browser_exec` just reported (see [SECURITY.md](SECURITY.md)). `local_files: [vision_analyze]`
under `tools` lifts that for a tool.

Only `memory` goes by `no_memory_writes` alone. To let mail change skills, name `skill_manage` in `tools.allow` **and** allow memory writes for that sender.
Later chats can follow skills written by mail. Read [the risks of skill edits](SECURITY.md#what-a-mail-can-do) before enabling them.
A sender's `tools` replaces all the common tool rules. Leave `memory` and `skills` out of `platform_toolsets.gmail` if nobody needs them.

The same limits apply when Hermes reviews the conversation afterwards.
Once the rules block skill edits for a mail, they stay blocked for that sender's thread. Start a new thread to use a new permission.

`terminal` runs only the listed commands and Python scripts, one at a time. Keep scripts and links to them outside the profile's `skills` folder, `skills.create_dir`, `skills.external_dirs`
and any folder with a `SKILL.md`. In a script path, `$HERMES_HOME` is the home of the profile running that mail.
Outside quotes, other variables, pipes and wildcards are refused. With `request_id_flag` a script gets the same id for all calls of one mail, for example to limit paid searches. Approval prompts are answered with no, because nobody is there to approve.

In `tools.commands`, the gateway checks paths in quotes and colon lists too. It refuses unreadable absolute paths.
Relative paths like `./run.sh` work outside skill folders. The check can't follow `cd` or a program's own change of folder.
A second shell can run quoted text, so [review those commands carefully](SECURITY.md#what-a-mail-can-do).

## One reply

The reply is stored before it is sent, together with a random id that travels in a header of the mail. When a send ends without a clear answer from Gmail, the plugin looks for that id
in the thread and in the sent mail. Found means sent. The plugin sends again only if a search begun after 90 seconds finds nothing.
After three unconfirmed sends it stops and `hermes gmail status` shows the reply as uncertain.

So there is at most one reply, unless Gmail's answer to a send gets lost and Gmail also hides the sent mail for longer than those 90 seconds. Then a second copy goes out.

A turn that a restart interrupted runs once more, since nothing was sent yet. If that is interrupted too, the sender gets the fallback text. When a
plugin is updated while a mail is being answered, the reply can come about two minutes later.

When Gmail refuses the account as a whole, for example because the sign-in was revoked or the API switched off, mail waits until that is repaired.

## Commands

| Command | What it does |
| --- | --- |
| `hermes gmail status [--json]` | Last sync, push and what is wrong with it, watch expiry, number of mails per state. Exit code 1 when something needs you |
| `hermes gmail check` | Tests the settings, sign-ins, mailbox, watch and subscription, and lists all problems at once |
| `hermes gmail renew` | Renews Gmail's watch now |
| `hermes gmail resync [--hours N]` | Looks through the last hours of the inbox again. Known mails are skipped |

## What it connects to, runs, stores and costs

- **Hosts.** The plugin's requests go to `gmail.googleapis.com` and, with push, to `pubsub.googleapis.com`. Hermes sends OAuth requests and renews grants at `oauth2.googleapis.com`. Service account requests go directly to Pub/Sub over HTTPS with a locally signed JWT. There is no telemetry.
  What a mail says goes to the model you chose for it, and the tools you allow go where they go.
- **In the background**, inside the gateway and only while it runs: a look at the mailbox every 5 minutes, or every 15 with push; with push also one request that waits for notifications, and
  one renewal of the watch a day. The plugin starts no other program. Commands and scripts run through Hermes's `terminal`, and only those you list.
- **On disk.** Hermes keeps the sign-in in its `auth.json` and the client and optional service account key in the mailbox profile's `.env`. The plugin keeps one SQLite file in its data folder. It holds ids, senders and states, and the text of a reply only until it is sent. Attached images are
  stored until the turn is over.
- **Hermes keeps the conversations.** Like those of every channel they are in its session database, `state.db` of the profile that ran the mail: the text of the mail, the answer and the tool calls, also with
  `no_memory_writes`. Its log has the subject and the first words of every mail.
- **Outside its own data** it reads `config.yaml` in `default`, in the mailbox profile and in each profile that runs mail. It checks the paths in `tools.scripts` and `tools.commands`
  for links and parent folders with `SKILL.md`. It reads a picture the agent wants to open to see whether it came with the mail.
  `gmail check` reads the plugin's `plugin.yaml` in routed profiles to compare versions and checks other profiles' Gmail stores (`gmail.db`) for the same mailbox.
- **Cost.** Every approved mail is at least one agent turn on your model. The Gmail API is free within its quota. Pub/Sub has a free monthly allowance, which one mailbox should stay far below;
  see [Google's prices](https://cloud.google.com/pubsub/pricing).

## Tests

Nothing in the tests reaches Google or a real Hermes home. The gateway tests use Hermes's own sign-in and lead it to a fake Google with a proxy.

```sh
uv run pytest -n 4                    # without Hermes: everything except the tests that need it
```

To include the tests that run a real gateway, run them from a Hermes checkout:

```sh
cd /path/to/hermes-agent
uv run --python 3.14 --extra all --with pytest --with pytest-xdist python -m pytest -n 4 /path/to/hermes-gmail/tests
```

## License

MIT. See [LICENSE](LICENSE). Started from [hermes-gmail-gateway](https://github.com/mhriemers/hermes-gmail-gateway) by Martijn Riemers, with ideas from
Brenner Spear's [Hermes pull request 10881](https://github.com/NousResearch/hermes-agent/pull/10881).
