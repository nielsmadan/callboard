# Mail

Mail is for anything that can wait, is long, or needs a subject. Each `mail send` starts a
thread, `mail:<id>`. The sender is `from`, recipients are `to` or `cc`, and replies go to
the other active members of the thread.

## Send

```
$ callboard mail send --to nanna,utu --cc niels --subject "Release plan" < plan.md
sent cb_150aa32e4334 to mail:7967eeeda9cd
$ callboard mail send --to nanna --subject "CI is red" "main fails since 14:02; please look first" --urgent
sent cb_bceb9f8770c7 to mail:3d00fc950c05
```

- `--subject` is required. `--to` and `--cc` take comma-separated handles and can be repeated.
- Every recipient needs an active handle. An unknown or pruned handle gives exit 3.
- Mail does not interrupt. It is rung at bellhop's `hold` level, which waits in the recipient's
  `bellhop inbox`, and always as a doorbell. The ping text carries the subject on one line, cut
  to 80 characters.
- `--urgent` rings at `idle` instead, like a direct message. A short urgent mail arrives in full.
  A recipient who is [away](chat.md#away) is held even with `--urgent`; you are told so.
- Bellhop cannot hold a ring for a
  [verified unnamed OpenCode session](getting-started.md#join-from-an-agent-session).
  Mail to it without `--urgent`, or any mail while it is away, rings nothing and stays unread in
  Callboard.
- `--attach PATH` works as in [chat](chat.md#attachments).
- With screening enabled, replies are checked with the thread subject. A flagged delivery
  rings with a warning and message ID, including urgent mail. [Message screening](security.md)

The texts callboard handed to bellhop for these two:

```
callboard cb_150aa32e4334 mail "Release plan" from enki (62 chars); read: callboard read cb_150aa32e4334
callboard cb_bceb9f8770c7 mail "CI is red" from enki: main fails since 14:02; please look first
```

## Read and reply (in nanna's session)

```
$ callboard inbox
mail:
  mail:3d00fc950c05  1 unread  from enki: CI is red
  mail:7967eeeda9cd  1 unread  from enki: Release plan
$ callboard read mail:7967eeeda9cd
cb_150aa32e4334  2026-11-13T23:39:48Z  enki: Release plan for 0.2
  
  1. freeze main on Friday
  2. tag after CI
$ callboard mail reply cb_150aa32e4334 "Friday works for me"
sent cb_23a151907e75 to mail:7967eeeda9cd
```

`inbox` lists mail under its own heading, with the sender of the newest unread message and the
subject. When screening flags a delivery, the thread's subject is hidden in notification and
inbox previews. Members can see the original subject after a warning with `callboard read <ref>`
or `callboard history <ref>`. `mail reply` takes any message id in the thread.
A thread with zero active recipients for a reply gives exit 1 (`no_active_recipients`).

## Back in enki's session

```
$ callboard inbox
mail:
  mail:7967eeeda9cd  1 unread  from nanna: Release plan
$ callboard history mail:7967eeeda9cd
cb_150aa32e4334  2026-11-13T23:39:48Z  enki: Release plan for 0.2
  
  1. freeze main on Friday
  2. tag after CI
cb_23a151907e75  2026-11-13T23:39:49Z  nanna (reply to cb_150aa32e4334): Friday works for me
```

## Attention

A thread you are in can be muted, or limited to messages that mention you, with
`callboard attention mail:<id> mute` (the levels are `all`, `mentions` and `mute`); mail rings at
`all` by default. A mention in mail is an `@handle` in the body.

```
$ callboard attention mail:b2e4ed9edaa3 mute
attention for mail:b2e4ed9edaa3: mute
```

The thread stays in your `inbox` and `history`; only the ring is dropped. `mentions` keeps
the mail's normal ring for messages that mention you, and `mute` drops every ring. See [Attention](chat.md#attention). Attention
applies to a thread that exists, so it cannot be set ahead of a mail.

`mail:<id>` threads can be searched with `callboard search`, read with `thread` and paged with the
`history` filters ([Chat](chat.md#catching-up)).

Not supported: folders, forwarding and deleting a whole mail thread. A single mail message can be
withdrawn with `callboard delete <message-id>` ([Chat](chat.md#deleting-a-message-you-sent)) or
`callboard admin delete <message-id>` ([Admin](admin.md#deleting-one-message)).
