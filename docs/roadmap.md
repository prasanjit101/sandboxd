# What to build next

A proposal from 28 December 2026. The four steps are not built yet.

- [The goal](#the-goal)
- [Open source first](#open-source-first)
- [Step 0: find out cheaply](#step-0-find-out-cheaply)
- [Step 1: needed for the first client](#step-1-needed-for-the-first-client)
- [Step 2: before you host it for other people](#step-2-before-you-host-it-for-other-people)
- [Step 3: when somebody asks](#step-3-when-somebody-asks)
- [Not planned](#not-planned)
- [What is known, and what isn't](#what-is-known-and-what-isnt)

## The goal

Small businesses each get their own AI agent, for example one made with the Claude Agent SDK. It runs in its own sandbox, works
for hours, and reaches only that business's tools. Other people can use sandboxd for the same thing.

**sandboxd runs agents safely. It is not the platform.** Schedules ("every morning"), incoming email, approvals, the chat window
and billing belong in a program on top of it.

## Open source first

The plan for now: others run sandboxd on their own servers. You host it only for your own clients. Hosting it for strangers can come
later, and needs all of step 2 before the first of them.

Done on 28 December 2026: the license (Apache-2.0), [how to report a security problem](../SECURITY.md), limits on requests, and the email
address in the commits. There are no keys in the files or the history.

When the repository becomes public:

- **Turn on private reports** on GitHub: Settings > Security > Private vulnerability reporting. SECURITY.md relies on it.
- **Keep the warning in the README** that nobody has reviewed the security yet.

## Step 0: find out cheaply

Before building anything:

1. **Copy this repository to a private remote.** It exists only on this machine.
2. **Run `deploy.sh` on a real server.** So far it ran only in a container.
3. **Let a real agent work for some hours** in a sandbox there, with a real model. Watch memory, disk and saves. Tests so far
   lasted seconds and used a stand-in for the model.
4. **Find one friendly business** and write down which tools its agent needs. That decides how secrets have to work.

## Step 1: needed for the first client

In this order.

### 1. Secrets stay outside the sandbox

**Today** a key that an agent uses is in its sandbox, where a malicious email or web page can talk the agent into giving it away.
The proxy can't help yet: it passes encrypted connections on and can't add anything to them.

**Change:** a sandbox is created with secrets, each for one host. A program calls `http://127.0.0.1:3128/api.example.com/...`, and
the proxy adds the key and goes on over HTTPS. bloodbox does it like this. The Agent SDK can use such an address for Claude, through
`ANTHROPIC_BASE_URL`.

**Limits:** programs that insist on `https://` can't use it. Give the agent a tool that runs outside the sandbox for those. And it
protects the key, not what the key allows: an agent can still be talked into sending an email. So use keys that can do little.

**Done when** an agent works with Claude and one other service, and no key can be found anywhere in its sandbox or its saves.

### 2. Long jobs

**Today** a call lasts at most an hour. Background jobs last longer, but don't keep the sandbox from expiring, and you have to look
into a log file.

**Change:** start a job and get its id, read its output while it runs, stop it, see how it ended. A sandbox doesn't expire while a job
runs, up to a limit.

**No automatic restart.** The agent may already have sent the invoice. sandboxd reports that the job died, and the program on top
continues the agent's conversation, which is in the saved files.

**Done when** a job of 8 hours can be followed live, also after the client has lost its connection, and a restart of sandboxd is
reported as such.

### 3. Sizes

**Today** each sandbox has 1 CPU, 512 MB and 2 GB of disk. Anthropic suggests starting with 1 GB and 5 GB for each agent.

**Change:** choose the size when creating one. This is more than two constants:

- The server has to count memory and disk, not sandboxes, and each user needs a total.
- Saves stop at 3 GB unpacked, at about 100,000 files, and at 5 GB for each user. Larger disks need larger limits, and standing still
  for longer while saving.
- The two sandboxes kept ready have the standard size. Others take about 0.2 s to start.

**Done when** a sandbox with 1 GB and 5 GB can be filled, saved and started again, and a user can't get more than their total.

### 4. An image for agents

**Today** each new sandbox would install the Agent SDK, which takes 20 seconds and 360 MB in each client's save.

**Change:** a second image with the SDK and office tools, chosen by name when creating. A saved sandbox has to remember its image, as
a save holds only what differs from it. Measure a browser before adding one, it may need more than 1 GB.

## Step 2: before you host it for other people

Who runs their own server gains from these too.

| | Today | Change |
| --- | --- | --- |
| **5. Users** | Lines in a file, keys in plain text | Create, change and revoke them through the API, and store only a hash of their keys. A platform makes one user for each client: files, limits and usage are already separate |
| **6. A log** | None | Who started what and when, and which hosts it reached. No contents |
| **7. Backups** | By hand | Every night to a bucket, encrypted, as they hold clients' files. Practise restoring once |
| **8. Updates** | gVisor and the image by hand | A message when gVisor has a new release |
| **9. Security review** | [The brief](security-review.md) is ready | After 1 to 6, as these change what has to be reviewed. Then fix what it finds |

Real clients need a server of their own from the start. sandboxd may use 2.5 GB on this one, which is two agents of 1 GB.

## Step 3: when somebody asks

| | Good to know |
| --- | --- |
| E2B's API | Its client reads the output of every command live, so this needs step 1.2. Start with commands and files, tested with E2B's own Python client. E2B changes often, so it is lasting work |
| Links to a server in a sandbox | Needs a domain of its own and a wildcard certificate |
| Clients for TypeScript, an MCP server | Until then, the HTTP API works from anywhere |
| Users build their own images | Building runs their code, so that has to happen in a sandbox too |
| A dashboard | Usage and saves can already be listed |
| A client's office network | A tunnel for each client. sandboxes reach only public HTTPS addresses today |
| Several servers | When one is full |

## Not planned

- **A virtual machine monitor of our own**, like BloodVM or TachyonVM.
- **Saving memory and running programs.** Files and the agent's conversation are enough to go on.
- **GPUs and full desktops.**

Who needs these is better off with [E2B on their own server](https://github.com/e2b-dev/runtime/tree/main/embed), which is free. It
needs KVM and recommends 12 GB of memory.

## What is known, and what isn't

Tried on 28 December 2026 with Agent SDK 0.2.205 and a stand-in for the model:

| | |
| --- | --- |
| The agent runs commands and gets their results | Works |
| Its conversation and files go on in a new sandbox | Works, open again in 1.4 s |
| It reaches Claude's API, and not a site that isn't allowed | Works |
| Memory while it waits for a tool | 130 MB |
| Memory while it installs pandas and writes a spreadsheet | 232 MB at most |

**Not known:**

- How much memory an agent needs after hours. Anthropic says it grows.
- Whether anybody wants this. No user has been asked, and E2B and bloodbox can be run for free. What sandboxd has over them is that it
  needs no KVM and little memory.
- Whether [Managed Agents](https://platform.claude.com/docs/en/managed-agents/overview) would do. Anthropic runs the agent there, and
  its tools can run on your own server. Compare it before step 2, as it could replace much of this.
