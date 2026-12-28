# Hermes Agent backend

Hermes' terminal, file tools and execute_code then run in a sandboxd sandbox, one per conversation.
Needs Hermes 1.1.0 or newer, on the same machine as sandboxd.

```sh
mkdir -p ~/.hermes/plugins
ln -s /opt/services/sandboxd/python/hermes-plugin ~/.hermes/plugins/sandboxd     # link, don't copy
(umask 077; grep ^SANDBOXD_TOKEN= /opt/services/sandboxd/.env >> ~/.hermes/.env)
echo SANDBOXD_ALLOW=packages >> ~/.hermes/.env                                   # optional: internet access
hermes plugins enable sandboxd
hermes config set terminal.backend sandboxd
```

Restart a running gateway afterwards. If you once set `terminal.lifetime_seconds`, set it back to 300: above 600 the
first command after a break fails, and the agent has to repeat it.

- A conversation keeps its files, also when you resume it after a restart of Hermes. A new one starts empty.
  Work without a conversation, such as cron jobs and kanban workers, shares one sandbox per Hermes home.
- Background processes end with the sandbox, 10 minutes after its last use; Hermes watching them counts as use.
  If it dies, for example out of memory, its files go back to the last save, normally at most 30 seconds old, with large projects a few minutes.
  The agent is told.
- `hermes config set terminal.container_persistent false` keeps nothing: files are gone after 5 minutes without use.
- After a change of `SANDBOXD_ALLOW`, a conversation can't run commands until its old sandbox has ended,
  10 minutes after its last use.
- Hermes doesn't ask before dangerous commands, they can only break the sandbox and its files. With `SANDBOXD_ALLOW`
  they can also send data out.
- There is no live output, and Hermes' skill files are not in the sandbox.

Saves stay until you delete them, also those of deleted conversations. This deletes what was not used for 30 days:

```sh
export SANDBOXD_TOKEN=$(sed -n s/^SANDBOXD_TOKEN=//p /opt/services/sandboxd/.env)
PYTHONPATH=/opt/services/sandboxd/python python3 -c '
import sandboxd, time
for s in sandboxd.saved():
    if s["name"].startswith("hermes-") and s["time"] < time.time() - 30 * 86400:
        sandboxd.forget(s["name"])'
```
