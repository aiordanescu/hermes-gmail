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
- **Only reading tools, unless you allow more.** By default mail can search the web, look at its pictures and use installed skills. Every other tool, script and command has to be named. (Memory has a switch of its own, below.) Approval prompts are answered with no, and `/commands` in a mail are just text.
- **Memory is up to you, per sender.** Start somebody without the agent's own context, keep their mail out of its memory, or both. See [What a sender gets](#what-a-sender-gets).
- **Conversations stay apart.** Every sender and thread has a session of its own.
- **Your Google sign-in is only read**, never changed, so other tools can share it. There is no public port and no webhook.
- **A typo stops the channel** instead of quietly opening it: an unknown or empty setting is an error.

No filter makes a model immune to what it reads. [SECURITY.md](SECURITY.md) says what is checked, in which order, and what is left to you.

## What you get

- **One mail, one reply**, also after a crash, a restart or a lost connection. See [what is and isn't guaranteed](#one-reply).
- **Every approved mail gets an answer.** When the model fails or stays silent, a fixed text of yours goes out instead.
- **Reply or reply all**, for everybody or per sender.
- **Seconds, not minutes**: Gmail wakes the gateway through Pub/Sub. Polling works too.
- **Tables and links that read well on a phone**, with a plain-text version of the same answer.

It uses the Gmail API and the Hermes plugin SDK (`hermes_sdk`), so it needs Hermes 1.1.0 or later. Tested against Hermes 1.1.1 on Python 3.14.

## Set up

Give the agent a mailbox of its own. Never use your personal one: the agent answers from it.

1. **Google Cloud project.** Enable the Gmail API, set up the OAuth consent screen (Internal for Workspace; an External app in Testing loses
   its token after 7 days), and create an OAuth client of type "Desktop app". Save its JSON as `~/.hermes/google_client_secret.json`.
2. **Token.** Sign in as the agent's mailbox and save the authorized-user JSON as `~/.hermes/google_token.json`. The Google Workspace skill
   of Hermes writes exactly this file, and the plugin can share it: it only reads the file and never changes it. The scope
   `gmail.modify` covers everything; `gmail.readonly` plus `gmail.send` is the minimum.
3. **Install and enable.**

   ```sh
   hermes plugins install aiordanescu/hermes-gmail/gmail
   hermes plugins enable gmail-platform
   ```

4. **Settings** in `~/.hermes/config.yaml`, then restart the gateway with `hermes gateway restart`:

   ```yaml
   platforms:
     gmail:
       enabled: true
       extra:
         address: agent@example.com
         allow_from: [alice@example.com, bob@example.org]
   ```

`hermes gmail check` lists everything that is still wrong. Mail that arrived before the first start is never answered.

### Push

Without this the plugin polls every five minutes. With it, Gmail tells the gateway about new mail within seconds. The topic and the subscription must be in the
same project as the OAuth client.

```sh
gcloud pubsub topics create gmail-events
gcloud pubsub subscriptions create hermes-gmail --topic gmail-events --expiration-period never
gcloud pubsub topics add-iam-policy-binding gmail-events \
    --member serviceAccount:gmail-api-push@system.gserviceaccount.com --role roles/pubsub.publisher
```

```yaml
      extra:
        watch_topic: projects/example-project/topics/gmail-events
        subscription: projects/example-project/subscriptions/hermes-gmail
        pubsub_credentials: {mode: service_account, file: /path/to/key.json}
```

| `mode` | Credentials for Pub/Sub |
| --- | --- |
| `adc` (default) | Application Default Credentials; no `file` |
| `service_account` | A service account key with `roles/pubsub.subscriber` on the subscription |
| `authorized_user` | An OAuth user token with the Pub/Sub scope. The file needs no `type` field |

A notification only wakes the gateway. What is new comes from Gmail's history, so a lost or repeated notification changes nothing. The plugin renews
Gmail's watch every day and still looks by itself every 15 minutes.

## Who may write

| Setting | Meaning |
| --- | --- |
| `allow_from` | Exact addresses. `alice+x@example.com` is not `alice@example.com` |
| `allowed_domains` | Exact domains. `example.com` admits everybody there, but nobody at `mail.example.com` |

At least one of them must have an entry. There are no wildcards. Hermes has a second gate of its own, behind the plugin's. It reads `allow_from` as well, but it doesn't know
domains. So when you use `allowed_domains`, also set `GMAIL_ALLOW_ALL_USERS=true` in `~/.hermes/.env`. That opens Hermes's gate for this
platform only. The plugin's two lists still decide, and nothing can switch them off. If you use `GMAIL_ALLOWED_USERS` or `GATEWAY_ALLOWED_USERS`, those win over
`allow_from` in Hermes's gate, so they must contain the same addresses.

Being on a list isn't enough. The mail must have exactly one sender, an envelope sender equal to it, and a DKIM signature of the sender's own domain
that Gmail found valid. Newsletters, automatic replies, bounces, list mail, spam and the agent's own mail are ignored. [SECURITY.md](SECURITY.md) has the
details. Domains that don't sign their mail are refused, unless you set `accept_spf_only`; read there why that is weaker.

## Settings

All under `platforms.gmail.extra`. An unknown key is an error, so a typo can't weaken anything unnoticed.

| Key | Default | Meaning |
| --- | --- | --- |
| `address` | required | The agent's mailbox. Must be the one the token belongs to |
| `allow_from`, `allowed_domains` | | See above |
| `token_file`, `client_secret_file` | in the Hermes home | Google sign-in, only read |
| `watch_topic`, `subscription`, `pubsub_credentials` | none | See [Push](#push) |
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
| `no_memory_writes` | Nothing from the mail gets into the agent's memory or skills, also not through the review Hermes runs after a turn |

Set them for everybody at the top level, or for one address or one `@domain` in `senders`. The entry for a sender wins.

`no_memory_writes` covers what Hermes itself writes. A memory provider that records every turn on its own can't be stopped from here: turn that off in the provider, or run these
senders in a clean profile without one. A tool of an MCP server that saves something runs only if `tools.allow` names it.

```yaml
        ignore_rules: true            # everybody else
        no_memory_writes: true
        senders:
          alice@example.com: {ignore_rules: false, no_memory_writes: false}     # the owner
```

`ignore_rules` needs a second, clean profile, because Hermes has no such switch for a single chat. Mail of these senders runs in the chat `agent@example.com/clean`, and one route sends that chat to the
profile:

```sh
hermes profile create mail-clean
hermes -p mail-clean plugins install aiordanescu/hermes-gmail/gmail
hermes -p mail-clean plugins enable gmail-platform
```

```yaml
gateway:
  multiplex_profiles: true
  profile_routes:
    - {name: gmail-clean, platform: gmail, chat_id: agent@example.com/clean, profile: mail-clean}
```

The clean profile has a context of its own, and that is what these senders get. Hermes writes a standard `SOUL.md` into a new profile, so edit it. Set the model and the toolsets in the
profile's own `config.yaml`, and switch its memory off:

```yaml
memory: {memory_enabled: false, user_profile_enabled: false}
```

Leave the `gmail` platform out of that file: only the first profile reads the mailbox. The gateway doesn't connect to Gmail while the route or the plugin in that profile is missing, or when a
`gmail` route names a thread. A turn that still ends up in the wrong profile is stopped before the model sees it.

### A model of its own

The mailbox is the channel, so one entry sets the model for all senders without `ignore_rules`. The others use the model of the clean profile.

```yaml
platforms:
  gmail:
    channel_overrides:
      agent@example.com: {provider: my-local-server, model: my-model}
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
            - {path: $HERMES_HOME/skills/shopping/scripts/search.py, request_id_flag: --request-id}
          browser_blocked_hosts: [mail.google.com, accounts.google.com]
```

`memory` and `skill_manage` are the exception: `no_memory_writes` alone decides about them, whatever `allow` says. Leave the toolsets `memory` and `skills` out of `platform_toolsets.gmail`
if nobody should have them.

`terminal` runs only the listed commands and Python scripts, one at a time. Anything else a shell would act on, such as pipes, variables and wildcards, is refused. With `request_id_flag` a script gets the same id for all calls of one mail, for
example to limit paid searches. Approval prompts are answered with no, because nobody is there to approve.

## One reply

The reply is stored before it is sent, together with a random id that travels in a header of the mail. When a send ends without a clear answer from Gmail, the plugin looks for that id
in the thread. Found means sent. Not found after 90 seconds means the same mail is sent again, at most three times in all. After that it is left alone and
`hermes gmail status` shows it as uncertain.

This isn't a proof of exactly one reply. If Gmail accepts a mail but doesn't show it in the thread for longer than 90 seconds, a second copy goes out.

A turn that a restart interrupted runs once more, since nothing was sent yet. If that is interrupted too, the sender gets the fallback text. When a
plugin is updated while a mail is being answered, the reply can come about two minutes later.

When Gmail refuses the account as a whole, for example because the sign-in was revoked or the API switched off, mail waits until that is repaired.

## Commands

| Command | What it does |
| --- | --- |
| `hermes gmail status [--json]` | Last sync, push, watch expiry, number of mails per state. Exit code 1 when something needs you |
| `hermes gmail check` | Tests the settings, token, mailbox, watch and subscription, and lists all problems at once |
| `hermes gmail renew` | Renews Gmail's watch now |
| `hermes gmail resync [--hours N]` | Looks through the last hours of the inbox again. Known mails are skipped |

The state is one SQLite file in the plugin's data folder. It holds ids, senders and states, and the text of a reply only until it is sent.

## Tests

Nothing in the tests reaches Google or a real Hermes home.

```sh
uv run pytest -n 4                    # without Hermes: everything except the tests that need it
```

To include the tests that run a real gateway, run them from a Hermes checkout:

```sh
cd /path/to/hermes-agent
uv run --python 3.14 --extra all --extra google-chat --with pytest --with pytest-xdist python -m pytest -n 4 /path/to/hermes-gmail/tests
```

## License

MIT. See [LICENSE](LICENSE). Started from [hermes-gmail-gateway](https://github.com/mhriemers/hermes-gmail-gateway) by Martijn Riemers, with ideas from
Brenner Spear's [Hermes pull request 10881](https://github.com/NousResearch/hermes-agent/pull/10881).
