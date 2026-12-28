# Security

sandboxd runs code that isn't trusted. **Nobody independent has reviewed it yet.** Read
[what to do before you let strangers in](docs/setup.md#before-you-let-strangers-in).

## Report a problem

**Please don't open a public issue** for a way out of a sandbox, to another user's files, to a key, or to end the service for others.

- On GitHub: **Security > Report a vulnerability** in this repository. Only the maintainers see that.
- Or by email to prasanjitdutta45@gmail.com, with "sandboxd" in the subject.

Say what an attacker gains and how to repeat it. Try it only on your own server. There is no reward.

Only the newest version gets fixes. Problems in gVisor itself go to [gVisor](https://github.com/google/gvisor/security/policy).
What we know already is in [the brief for reviewers](docs/security-review.md#what-we-know-already).
