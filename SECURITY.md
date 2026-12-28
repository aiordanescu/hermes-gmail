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
- Tools that `tools.allow` doesn't name are refused, also when the check itself fails. `terminal` runs only the scripts and commands you listed. `memory` and `skill_manage` go by
  `no_memory_writes` instead.
- Marks such as `@file:notes.txt`, which Hermes replaces with the file before a turn, are made harmless. So a forwarded mail can't pull in files, folders or pages.
- **A gap while Hermes loads its plugins again:** in Hermes 1.1.1, a tool call made in that moment runs without asking any plugin, so also without `tools.allow`. It happens when a plugin is installed,
  enabled or updated while the gateway runs. Stop the gateway first, or do it when no mail is being answered. Hermes also updates plugins by itself once a day:
  `hermes plugins auto-update off` turns that off, in the clean profile too. The toolsets in `platform_toolsets.gmail` hold even then, so list only what mail needs.
- Hermes may describe a picture before the turn, for a model that can't see. So pictures are left out unless `tools.allow` has `vision_analyze`.
- Approval prompts are always answered with no.
- A mail can't run Hermes commands such as `/new`, and with `no_memory_writes` Hermes writes nothing from it into its memory or skills.

**The check on `browser_exec` is a safety net, not a sandbox.** That tool runs Python on the host of the agent. The plugin refuses code with imports, names or addresses that a page visit doesn't need, as far as the code shows them; an address that is put together while it runs isn't seen. A determined attacker who controls
the model may find a way around it. Allow `browser_exec` only for people you trust, and only in a browser profile whose logins you would hand to them.

**What the agent knows, it can tell.** `SOUL.md` and Hermes's built-in memory are in every prompt. Set `ignore_rules` for senders who shouldn't hear from them; their mail then runs in a profile that
doesn't have them. That is about their own mail. With `reply_to: all`, a listed person who is copied in also gets answers written for somebody else, from a session that has them.

**What it reads, it can remember.** Set `no_memory_writes` for everybody whose mail shouldn't shape later answers to others. A memory provider that records every turn
on its own isn't covered: switch that off in the provider, or use `ignore_rules` with a profile that has none. The switch covers that sender's own mail: with `reply_to: all`, somebody who
got a copy and writes back quotes the answer into their own conversation, which may be remembered.

## Secrets and data

- The token and client files are only read. Access tokens stay in memory. When the token file gets another sign-in, it is used only if it belongs to the same mailbox.
- The plugin's own log lines contain ids and reason codes, but no addresses, subjects, text or tokens. With debug logging, a traceback can contain text of a mail.
- Hermes itself logs the names of its chats, here the agent's own address, and shows settings such as `GMAIL_ALLOWED_USERS` on its dashboard. Treat both as private.
- The state file is readable by its owner only. It keeps the text of a reply until it is sent, and the sender's address with the ids.
- Attached images are deleted after the turn.
