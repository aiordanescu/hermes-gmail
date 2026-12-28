# Security

Report a problem privately through a
[GitHub security advisory](https://github.com/aiordanescu/hermes-gmail/security/advisories/new), not in a public issue. Leave out real tokens and mail.

## What an attacker can try

Anybody can send mail to the agent's mailbox and write anything into it, including the sender's name and address. The plugin has to make sure that only people on your lists can start a turn, and that
even their mail can't do much harm.

## Who gets in

For a new mail the plugin asks Gmail for the headers only. All of these must hold, otherwise the mail is ignored without a reply:

- It is in the inbox, not in spam or trash, not a draft, and not sent by the mailbox itself.
- There is exactly one `From` with exactly one plain address. It is in `allow_from`, or its exact domain is in `allowed_domains`. The display name doesn't matter.
- `Return-Path` is that same address, and so is `Sender` if there is one.
- There is exactly one `Authentication-Results` header, and it is Gmail's. It reports a valid DKIM signature of exactly the sender's domain, and no failed DMARC check.
- It isn't automatic: no list headers, no automatic reply, no bounce, no bulk mail, no mail of this plugin.

Then the lists are checked again, as they are in `config.yaml` at that moment, the full mail is fetched and the headers are checked again. The lists are checked once more right before the
reply is sent.

**DKIM, not SPF alone.** SPF says that a server may send for a domain. Large mail services share their servers among all customers, so another customer can pass SPF for your domain. Such mail
doesn't carry your domain's signature. `accept_spf_only: true` accepts it anyway. Use that only for domains that don't sign and whose mail you would believe without a check.

**A domain is only as safe as all its accounts.** With `example.com` in `allowed_domains`, everybody who has or takes over a mailbox there can use the agent. Never list the domain of a public mail
service.

A Pub/Sub notification is only a reason to look. Nothing in it is believed.

## What a mail can do

The mail is framed as untrusted content for the model. That helps, but a model can be talked into things, so the rest is code:

- The reply goes to the authenticated sender in the same thread. `Reply-To` and anything the model writes can't change that. There is no way to send another mail.
- With `reply_to: all`, people in To and Cc get a copy, but only those on your lists, checked when the mail is taken up and again when the reply is written. Someone you remove
  while a finished reply waits for Gmail still gets it. Nobody proves those headers: a listed sender can name any listed person there, and with `allowed_domains` also a group address
  of that domain, whose members may be anybody.
- When you set `tools.allow`, only `memory` can run without being named there. It goes by `no_memory_writes`. Skill edits need both memory writes and `skill_manage` in the sender's `tools.allow`.
  This holds for the turn and the background review. Hermes reviews the whole thread, so a limit on memory writes or skill edits stays with that sender's thread. A failed tool check refuses the call.
- The plugin version in the profile that runs the mail sets the tool rules, so update the plugin in every profile. Before 2.1, allowing memory writes also allowed skill edits.
  Versions before 2.0 had no limit on which local pictures the agent could open.
- Marks such as `@file:notes.txt`, which Hermes replaces with the file before a turn, are made harmless. So a forwarded mail can't pull in files, folders or pages.
- **A gap while Hermes loads its plugins again:** in Hermes 1.1.1, a tool call made in that moment runs without asking any plugin, so also without `tools.allow`. It happens when a plugin is installed,
  enabled, disabled or updated while the gateway runs. Disabling this plugin during a turn removes its tool rules for the rest of that turn. Stop the gateway first. Hermes also updates plugins by itself once a day:
  `hermes plugins auto-update off` turns that off, in the clean profile too. The toolsets in `platform_toolsets.gmail` hold even then, so list only what mail needs.
- `vision_analyze` and `video_analyze` read any image or video that Hermes can read, and what they see goes to a model. For mail they open only the pictures of that mail, web addresses, and screenshots that
  `browser_exec` reported in the same turn. Any picture file that allowed browser code just wrote and named in its output counts as a screenshot, even a copy of a private picture.
  `tools.local_files` lifts this limit for a tool you name.
- Hermes may describe a picture before the turn, for a model that can't see. So pictures are left out unless `tools.allow` has `vision_analyze`.
- Approval prompts are always answered with no.
- A mail can't run Hermes commands such as `/new`, and with `no_memory_writes` Hermes writes nothing from it into its memory or skills.

**Keep terminal scripts where mail cannot edit them.** `terminal` runs only the scripts and commands you list. The plugin checks paths and links, even in quotes and colon lists.
To catch mistakes in your own commands, it fills in `~`, `$HOME`, `${HOME}`, `$HERMES_HOME` and `${HERMES_HOME}` at the start of a path.
If a path starts with another variable or a command substitution, it also checks the rest as a relative path.
It can't interpret shell code or see a path a command builds as it runs.
Startup and `hermes gmail check` rule out the profile's `skills` folder, `skills.create_dir`, `skills.external_dirs` and folders with a `SKILL.md`, even with skill edits off.
Each call checks `skills` and `SKILL.md` again. Absolute paths through folders the gateway can't read are refused.

For relative paths the plugin checks the running profile's `terminal.cwd` and `$HERMES_HOME`, the gateway's working folder and the user's home.
It skips unreadable relative paths and can't follow `cd`, a program's own change of folder or `PATH` searches.
Use absolute paths on the gateway's filesystem.
The plugin cannot check what a program loads or stop another process replacing a file after the check.
Only trust these scripts if you leave `write_file`, `patch`, `execute_code` and similar tools out of `tools.allow`, since they can let mail change the scripts too.

**The check on `browser_exec` is a safety net, not a sandbox.** That tool runs Python on the host of the agent. The plugin refuses code with imports, names or addresses that a page visit doesn't need, as far as the code shows them; an address that is put together while it runs isn't seen. A determined attacker who controls
the model may find a way around it. Allow `browser_exec` only for people you trust, and only in a browser profile whose logins you would hand to them.

**What the agent knows, it can tell.** `SOUL.md` and Hermes's built-in memory are in every prompt. Set `ignore_rules` for senders who shouldn't hear from them; their mail then runs in a profile that
doesn't have them. That is about their own mail. With `reply_to: all`, a listed person who is copied in also gets answers written for somebody else, from a session that has them.

**What it reads, it can remember.** Set `no_memory_writes` for everybody whose mail shouldn't shape later answers to others. A memory provider that records every turn
on its own isn't covered: switch that off in the provider, or use `ignore_rules` with a profile that has none. The switch covers that sender's own mail: with `reply_to: all`, somebody who
got a copy and writes back quotes the answer into their own conversation, which may be remembered.

**Skills can outlive the mail.** If you allow `skill_manage`, later sessions in that profile can follow a skill written by mail, including the owner's chats without mail's tool limits.
With `skills.inline_shell: true` (off by default), opening that skill can run commands even if mail has no `terminal`.

## Replies

There is at most one reply per mail, unless Google loses its answer to a send and hides the sent mail for longer than the 90 seconds the plugin waits. Then a second copy goes out.

**If somebody signs in with another mailbox at the very moment a reply is sent, the reply can go out from that mailbox.** The plugin asks Gmail whose sign-in it is right before every send. But when Google refuses the
access token of the send itself, Hermes renews it and sends once more, with the sign-in it has by then. The plugin can't stop that. It looks again after a send and writes an error into the log if
the mailbox is another one. Stop the gateway before you sign in with a different account.

## Secrets and data

- For OAuth, Hermes signs in to Google, stores the sign-in in its `auth.json`, renews it and puts the token on each request. It sends tokens only to the host that `plugin.yaml` names for that sign-in. The plugin never
  gets an OAuth token and doesn't read that file. It never uses the client secret. Only `hermes gmail check` asks Hermes for its value, to say whether it is set, and prints nothing of it.
- Since Hermes 1.1.2 and older need `kind: standalone` for this sign-in, the Gmail card on the dashboard doesn't show the plugin's variables. Set them in `.env`.
- There are two OAuth clients. The one for Gmail can read and send mail, and can't change or delete it. The one for Pub/Sub is only needed for OAuth push. Google's only permission for it covers all of Pub/Sub that
  the account can reach, so an account with nothing but *Pub/Sub Subscriber* on the one subscription is safest.
- With `pubsub_auth: service_account`, only the subscriber and its read-only diagnostics use `GMAIL_PUBSUB_SERVICE_ACCOUNT_JSON`.
  The plugin obtains this declared secret through Hermes's profile-scoped SDK, which calls `get_secret`. It checks the exact JSON
  against `pubsub_key_sha256` before parsing it. The SDK does not expose provenance. A single-profile process that already holds
  the identical pinned value can supply it too. Keep it only in the mailbox profile and restart after removal or rotation.
- The service account private key is a long-lived secret. Restrict it to one subscription (consume, optionally get), protect
  the profile and revoke exposed keys. The plugin uses PyJWT to sign a [self-signed JWT](https://google.aip.dev/auth/4111)
  for `https://pubsub.googleapis.com/`, valid for one hour and replaced after 55 minutes. It keeps the bearer in memory.
  No token exchange, impersonation, key-supplied endpoint, redirect, proxy, host client certificate or emulator is used.
  Direct HTTPS uses the platform certificate store through Hermes. On Linux, `SSL_CERT_FILE` and `SSL_CERT_DIR`
  can affect which certificates it trusts. The subscriber does not enable TLS key logging from `SSLKEYLOGFILE`.
  The plugin stores no key or bearer in the mailbox database.
- When somebody signs in again while the gateway runs, the plugin first asks Gmail whose mailbox it is. It neither reads nor answers mail in another one.
- The plugin's own log lines contain ids and reason codes, but no addresses, subjects, text or tokens. With debug logging, a traceback can contain text of a mail.
- **Hermes itself logs more:** the names of its chats, here the agent's own address, and at the start of every turn the first 80 characters of the message, so the subject or part of it, and with a short subject the first
  words of the mail. That is at the normal log level. Treat its log as private.
- **Hermes keeps every mail conversation** in the session database of the profile that ran it (`state.db`): the text of the mail, the answer and the results of tools. `no_memory_writes` doesn't change that. It only
  keeps the mail out of memory and skills. `hermes sessions prune --source gmail` deletes old ones.
- The state file is readable by its owner only. It keeps the text of a reply until it is sent, and the sender's address with the ids.
- Attached images are deleted after the turn.

## Nothing it finds on the machine

The plugin uses the sign-ins and the client of its own Hermes profile, and its own settings. If the subscriber fails, polling continues and the gateway reports the problem. It never falls back to something else: not to
Google's Application Default Credentials, `GOOGLE_*` or `CLOUDSDK_*` variables, the login of `gcloud`, a metadata server, `PUBSUB_EMULATOR_HOST`, `~/.netrc` or the token files and OAuth clients of
other tools. A test plants all of these on a machine and shows that they are neither read nor sent, and that `gcloud` isn't started, with a sign-in and without one.

The OAuth requests Hermes sends follow these machine settings:

- **Proxies:** `HTTPS_PROXY`, `ALL_PROXY` and `NO_PROXY`, and the proxy set in macOS or Windows. The proxy sees which host is called, but not the content. A login inside the proxy's address goes to the proxy.
- **Certificates:** those the operating system trusts, and in addition `SSL_CERT_FILE` and `SSL_CERT_DIR`. Whoever can add one there and sits on the way can read the traffic, the token included.
- **Key log:** if `SSLKEYLOGFILE` is set, Python writes the keys of these connections into that file. Whoever has the file and a recording of the traffic can read it, the token included.
- **Variables:** Hermes looks for `GMAIL_OAUTH_CLIENT_ID` and `GMAIL_OAUTH_CLIENT_SECRET` in the profile's `.env` first. In a gateway with one profile, it then takes them from the environment the gateway was started
  with. Hermes applies the same lookup to the optional subscriber secret, subject to the digest check above.
