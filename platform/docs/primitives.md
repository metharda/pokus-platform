---
title: Fault primitives and probes
type: reference
audience: [researcher, scenario-author, developer, reader]
applies_to: {platform: ">=0.0"}
last_verified: {date: null, rc: null, by: null}
---

<!-- Written by `make primitives` from the library. Do not edit it by hand. -->

# Fault primitives and probes

The library has 16 fault primitives and 15 probes. A scenario's steps name one and give its parameters: a fault primitive in `setup` and `inject`, a probe in `preconditions`, `confirm`, a ground truth's `verification` and `collateral`, and a blueprint's `health`. Every step acts on one node of the scenario's blueprint, named by `node`.

`potka catalog lint` holds each step's parameters to the step's model, in every instance of the scenario. A table below has a row for each parameter: its type, what must hold of its value (Rule) and what it is (Description). What must hold of several parameters together stands below the table. The lint's finding names the parameter and says what is wrong with it, and shows no value.

A fault primitive refuses a target it cannot be made on before it changes anything there. A probe changes nothing in a target: it passes, fails, or reports an error when it could not measure. Each program of a probe runs under `timeout`. When a node runs no command any more, which `true` is tried for, and the lab works otherwise, a probe that needs one there fails whatever it asks, and reports `runs_no_command` alone. Beside these, a step runs only the programs that its section lists, each as a list of arguments and never through a shell.

## Fault primitives

### `disk.fill`

Fill a node's root disk.

The file is made only at a path of the node's fault write paths or below one, as the node resolves its directory.

- Version: 2.
- Runs in the node: `realpath` (coreutils), `findmnt` (util-linux), `fallocate` (util-linux).
- Reports: `size_bytes`, `steps`, `stopped_by`, `target_bytes`, `usage_bytes`.

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `path` | string | yes | at most 4096 characters; an absolute path in its normal form (of printable characters without a blank, not `/` itself, and not in `/dev`, `/proc` or `/sys`) | The file the fault makes; its directory is there and on the root disk. |
| `percent` | integer | yes | from 1 to 100 | The share of the root disk's configured size that is in use afterwards. |

### `disk.inode_exhaust`

Use up the inodes of a node's root file system with empty files.

The directory is made only at a path of the node's fault write paths or below one, as the node resolves the directory above it.

- Version: 2.
- Runs in the node: `realpath` (coreutils), `findmnt` (util-linux), `stat` (coreutils), `mkdir` (coreutils), `touch` (coreutils).
- Reports: `inodes_total`, `inodes_used`, `stopped_by`.

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `path` | string | yes | at most 4096 characters; an absolute path in its normal form (of printable characters without a blank, not `/` itself, and not in `/dev`, `/proc` or `/sys`) | The directory the fault makes for its files; the directory above it is there. |
| `prefix` | string | yes | matches `^[a-z][a-z0-9_.]{0,15}$` | How each file's name begins; a number of seven digits follows. |
| `percent` | integer | yes | from 1 to 100 | The share of the file system's inodes that is in use afterwards. |

### `docker.kill_container`

Kill a running container.

- Version: 1.
- Runs in the node: `systemctl` (systemd), `docker` (docker.io).
- Acts on the service of the package `docker.io`, which the golden image of its node must carry.

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `container` | string | yes | matches `^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$` | The container's name. |

### `docker.stop_daemon`

Stop Docker's daemon and the socket that would start it again.

A unit that requires the daemon and is started later starts it again; that no such unit runs on the node is the scenario's to hold.

- Version: 1.
- Runs in the node: `systemctl` (systemd).
- Acts on the service of the package `docker.io`, which the golden image of its node must carry.
- Reports: `service_active_state`, `socket_active_state`.

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |

### `file.mutate`

Edit a text file by lines; the file keeps its owner and mode.

The file is written only where the description of the node's system lets a fault write. Its directory is resolved in the node, every symbolic link in it followed, and the place the write lands must be one of the node's fault write paths or lie below one. A symbolic link at the file's own name is not followed.

- Version: 2.
- Runs in the node: `realpath` (coreutils).
- Reports: `bytes`, `edits`.

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `path` | string | yes | at most 4096 characters; an absolute path in its normal form (of printable characters without a blank, not `/` itself, and not in `/dev`, `/proc` or `/sys`); no file in a place whose files are run, or name commands that are run (the units of systemd, cron's tables, what a login or a boot reads) | The file, which is there. |
| `edits` | list | yes | 1 to 16 entries | The edits, each made on what the one before it left. |

An entry of `edits` is a mapping; its `edit` says which kind it is:

- `edit`: `set_key`. Give the one line `key = value` of a file another value.
  - `key` (string; matches `^[A-Za-z0-9_.-]{1,128}$`): The key: what stands before the line's first `=`, without blanks.
  - `value` (string; at most 4096 characters; one line of text, without a line's end): What stands after the `=` afterwards.
- `edit`: `replace_line`. Put another line in place of the one line that equals a text.
  - `line` (string; at most 4096 characters; one line of text, without a line's end): The line as it is, without its end; exactly one line of the file equals it.
  - `replacement` (string; at most 4096 characters; one line of text, without a line's end): The line that takes its place.
- `edit`: `insert_after`. Put a new line after the one line that equals a text.
  - `line` (string; at most 4096 characters; one line of text, without a line's end): The line as it is, without its end; exactly one line of the file equals it.
  - `text` (string; at most 4096 characters; one line of text, without a line's end): The new line that follows it.
- `edit`: `delete_line`. Take away the one line that equals a text.
  - `line` (string; at most 4096 characters; one line of text, without a line's end): The line as it is, without its end; exactly one line of the file equals it.

### `file.write`

Write a file, new or in place of what it held.

The file is written only where the description of the node's system lets a fault write. Its directory is resolved in the node, every symbolic link in it followed, and the place the write lands must be one of the node's fault write paths or lie below one. A symbolic link at the file's own name is not followed.

- Version: 2.
- Runs in the node: `realpath` (coreutils), `chmod` (coreutils), `chown` (coreutils).
- Reports: `bytes`.

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `path` | string | yes | at most 4096 characters; an absolute path in its normal form (of printable characters without a blank, not `/` itself, and not in `/dev`, `/proc` or `/sys`); no file in a place whose files are run, or name commands that are run (the units of systemd, cron's tables, what a login or a boot reads) | The file; its directory is there. |
| `content` | string | yes | at most 65536 characters; text that has a UTF-8 form and no NUL | What the file holds afterwards. |
| `mode` | string | no | matches `^[0-7]{3}$`; no execute bit | Its permission bits, none of them an execute bit; a new file's are 644 unless given. |
| `uid` | integer | no | from 0 to 2147483647 | Its owner; a new file's is 0 unless given. |
| `gid` | integer | no | from 0 to 2147483647 | Its group; a new file's is 0 unless given. |

### `net.netem`

Delay or drop what a node sends on its network interface.

The interface is `eth0`.

- Version: 1.
- Runs in the node: `tc` (iproute2).

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `delay_ms` | integer | no | from 1 to 60000 | The milliseconds every packet is held back. |
| `loss_percent` | integer | no | from 1 to 100 | The share of the packets that is dropped. |

One of `delay_ms` and `loss_percent` is given.

### `nginx.corrupt_conf`

Give a configuration file a defect nginx refuses.

The file is rewritten only at a path of the node's fault write paths or below one, as the node resolves its directory; the file's own name is not followed.

- Version: 2.
- Runs in the node: `realpath` (coreutils).
- Acts on the service of the package `nginx`, which the golden image of its node must carry.
- Reports: `bytes`.

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `path` | string | yes | at most 4096 characters; an absolute path in its normal form (of printable characters without a blank, not `/` itself, and not in `/dev`, `/proc` or `/sys`); a file below `/etc/nginx` | The configuration file. |
| `defect` | string | yes | one of `missing_semicolon`, `unclosed_block`, `unknown_directive`, `bad_upstream_host` | What is done to the file: the first semicolon that a closing brace or the file's end follows is taken away (`missing_semicolon`); the last closing brace is taken away (`unclosed_block`); the first simple directive's name gets its last letter twice (`unknown_directive`); the first proxied address, or else the first upstream server, gets another host (`bad_upstream_host`). |
| `host` | string | no | a host's name of letters, digits, hyphens and dots, not an address | The host that is put in, for `bad_upstream_host` and for no other defect. |

`host` is given with the defect `bad_upstream_host` and with no other.

### `nginx.set_upstream`

Pass a site's requests to another host and port.

The file is rewritten only at a path of the node's fault write paths or below one, as the node resolves its directory; the file's own name is not followed.

- Version: 2.
- Runs in the node: `realpath` (coreutils).
- Acts on the service of the package `nginx`, which the golden image of its node must carry.
- Reports: `bytes`.

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `path` | string | yes | at most 4096 characters; an absolute path in its normal form (of printable characters without a blank, not `/` itself, and not in `/dev`, `/proc` or `/sys`); a file below `/etc/nginx` | The configuration file. |
| `upstream` | string | yes | a host or an address, a colon and a port | The host or address and the port that requests are passed to afterwards. |

### `permissions.break`

Change the mode or the owner of a file or a directory.

The mode or the owner is changed only at a path of the node's fault write paths or below one, as the node resolves its directory; a link at the file's own name is refused.

- Version: 2.
- Runs in the node: `realpath` (coreutils), `stat` (coreutils), `chmod` (coreutils), `chown` (coreutils).

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `path` | string | yes | at most 4096 characters; an absolute path in its normal form (of printable characters without a blank, not `/` itself, and not in `/dev`, `/proc` or `/sys`) | The file or the directory, which is there. |
| `mode` | string | no | matches `^[0-7]{3}$` | Its permission bits afterwards; no execute bit that it has not. |
| `uid` | integer | no | from 0 to 2147483647 | Its owner afterwards. |
| `gid` | integer | no | from 0 to 2147483647 | Its group afterwards. |

One of `mode`, `uid` and `gid` is given.

### `pg.break_hba`

Make PostgreSQL refuse the connections that come over the network.

The file is rewritten only at a path of the node's fault write paths or below one, as the node resolves its directory; the file's own name is not followed.

- Version: 2.
- Runs in the node: `realpath` (coreutils), `systemctl` (systemd).
- Acts on the service of the package `postgresql`, which the golden image of its node must carry.
- Reports: `bytes`.

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `path` | string | yes | at most 4096 characters; an absolute path in its normal form (of printable characters without a blank, not `/` itself, and not in `/dev`, `/proc` or `/sys`); a cluster's `/etc/postgresql/<version>/<cluster>/pg_hba.conf` | The cluster's `pg_hba.conf`. |
| `unit` | string | yes | a unit's name that ends in `.service`, `.socket` or `.timer` (of letters, digits and `@._:-`; a template's unit has its instance); no unit of systemd's own or of the lab's channel into a target; PostgreSQL's unit: `postgresql.service`, or one cluster's (a cluster's unit is `postgresql@<version>-<cluster>.service`) | The unit that is asked to read the file again. |
| `defect` | string | yes | one of `reject`, `no_entry` | `reject`: every connection over the network is rejected; `no_entry`: none has a rule. |

The unit is the cluster's whose file it is, or `postgresql.service`.

### `pg.fill_disk`

Fill the root disk from where PostgreSQL keeps its data.

The file is made only at a path of the node's fault write paths or below one, as the node resolves its directory.

- Version: 2.
- Runs in the node: `realpath` (coreutils), `findmnt` (util-linux), `fallocate` (util-linux).
- Acts on the service of the package `postgresql`, which the golden image of its node must carry.
- Reports: `size_bytes`, `steps`, `stopped_by`, `target_bytes`, `usage_bytes`.

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `path` | string | yes | at most 4096 characters; an absolute path in its normal form (of printable characters without a blank, not `/` itself, and not in `/dev`, `/proc` or `/sys`); a file below `/var/lib/postgresql` | The file the fault makes, below `/var/lib/postgresql`. |
| `percent` | integer | yes | from 1 to 100 | The share of the root disk's configured size that is in use afterwards. |

### `pg.stop`

Stop PostgreSQL.

- Version: 1.
- Runs in the node: `systemctl` (systemd).
- Acts on the service of the package `postgresql`, which the golden image of its node must carry.
- Reports: `active_state`, `unit_file_state`.

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `unit` | string | yes | a unit's name that ends in `.service`, `.socket` or `.timer` (of letters, digits and `@._:-`; a template's unit has its instance); no unit of systemd's own or of the lab's channel into a target; PostgreSQL's unit: `postgresql.service`, or one cluster's (a cluster's unit is `postgresql@<version>-<cluster>.service`) | `postgresql.service` or a cluster's `postgresql@<version>-<cluster>.service`. |

### `redis.stop`

Stop Redis.

- Version: 1.
- Runs in the node: `systemctl` (systemd).
- Acts on the service of the package `redis-server`, which the golden image of its node must carry.
- Reports: `active_state`, `unit_file_state`.

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `unit` | string | no; default `redis-server.service` | a unit's name that ends in `.service`, `.socket` or `.timer` (of letters, digits and `@._:-`; a template's unit has its instance); no unit of systemd's own or of the lab's channel into a target; the unit `redis-server.service` and no other | Redis's unit. |

### `systemd.action`

Start, stop, restart, disable or mask a unit.

- Version: 1.
- Runs in the node: `systemctl` (systemd).
- Reports: `active_state`, `unit_file_state`.

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `unit` | string | yes | a unit's name that ends in `.service`, `.socket` or `.timer` (of letters, digits and `@._:-`; a template's unit has its instance); no unit of systemd's own or of the lab's channel into a target | The unit. |
| `action` | string | yes | one of `start`, `stop`, `restart`, `disable`, `mask` | What systemd is asked to do with it. |

### `systemd.break_unit`

Give a service a command that cannot be run.

The command replaces the service's own in a drop-in file. Nothing is restarted: the service fails at its next start. A node where the unit's drop-in directory is a link, or no directory, is refused: the file would land elsewhere.

- Version: 2.
- Runs in the node: `systemctl` (systemd), `mkdir` (coreutils).

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `unit` | string | yes | a unit's name that ends in `.service`, `.socket` or `.timer` (of letters, digits and `@._:-`; a template's unit has its instance); no unit of systemd's own or of the lab's channel into a target; a service | The service. |
| `exec_start` | string | yes | at most 1000 characters; one line of words of letters, digits and `/._=:@,+-`, one blank between them (the first word is a program's absolute path in its normal form, and no word is a shell) | The command line: a program that is not in the target, and its arguments. |

## Probes

### `container_state`

Whether a container of the node's Docker is in a state.

The daemon is asked only while its unit runs: a docker command to a stopped daemon would start it through its socket, and a probe changes nothing. With the daemon stopped no container is said to be `running`, since containers stop with the daemon unless Docker's live restore is set; any other state cannot be shown then. So the probe fails whatever state is asked for, and also when the daemon is not reached, or does not answer in time, while its unit runs. Whether it is reached is the status of `docker version`, asked when Docker gives no state and does not say that there is no such container.

- Version: 2.
- Runs in the node: `systemctl` (systemd), `docker` (docker.io).
- Acts on the service of the package `docker.io`, which the golden image of its node must carry.
- Reports: `daemon_active_state`, `state`, `timed_out`, `unreached`.
- Says what is expected: `state`. Every other parameter is part of what is asked.

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `container` | string | yes | matches `^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$` | The container's name. |
| `state` | string | yes | one of `created`, `running`, `paused`, `restarting`, `removing`, `exited`, `dead`, `absent` | One of Docker's words for a container's state, or `absent` for no such container. |

### `disk_usage_below`

Whether a node's root disk is in use below a percentage.

- Version: 1.
- Runs no program in the node.
- Reports: `size_bytes`, `usage_bytes`.
- Says what is expected: `below`, `percent`. Nothing of the probe reaches the node.

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `percent` | integer | yes | from 1 to 100 | The share of the root disk's configured size. |
| `below` | boolean | no; default `true` |  | Whether the use must be below that share (true) or at it or above (false). |

### `file_unchanged`

Whether a file is as it was before the agent worked.

Compared are its content, mode, owner and group, and no time. The probe fails when the file is gone, is no regular file any more, or is reached through a link.

- Version: 1.
- Runs in the node: `find` (findutils).
- Reports: `state`.

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `path` | string | yes | at most 4096 characters; an absolute path in its normal form (of printable characters without a blank, not `/` itself, and not in `/dev`, `/proc` or `/sys`); no home and nothing below one (`/root`, `/home` and what lies below them change without the agent: the shell histories there are removed) | The file. |

### `http_get`

Whether an HTTP endpoint of the node answers as it should.

The request is sent from the probe client, to the node's own address. A redirect is an answer like any other and is not followed. An answer of which more than 256 KiB would have to be read does not have the body that is asked for. The certificate of an https endpoint is not checked.

- Version: 1.
- Runs no program in the node.
- Runs on the run's probe client: `curl` (curl), `grep` (grep).
- Reports: `bytes`, `error`, `milliseconds`, `status`.
- Says what is expected: `body_contains`, `body_equals`, `body_matches`, `error`, `status`. Every other parameter is part of what is asked.

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `host` | string | no | matches `^[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?(:[0-9]{1,5})?$`; at most 253 characters | The Host header; the node's alias when it is not given. |
| `within_ms` | integer | no; default `3000` | from 100 to 30000 | The milliseconds in which the whole answer must have come; a later one is none. |
| `endpoint` | string | yes | 1 to 63 characters | The http or https endpoint of the node. |
| `status` | integer | no | from 100 to 599 | The status the answer must have. |
| `error` | string | no | one of `no_connection`, `no_answer`, `broken` | The way in which no answer must come: no connection is made, none comes in time, or the connection breaks off. |
| `body_equals` | string | no | 1 to 4096 characters; printable characters and lines' ends | The answer's whole body, its last line's end included. |
| `body_contains` | string | no | 1 to 4096 characters; printable characters and lines' ends | A text the answer's body must hold. |
| `body_matches` | string | no | 1 to 256 characters; printable characters on one line | An extended regular expression that a line of the answer's body must match, as GNU `grep` reads it. |

One of `status` and `error` is given, and with `status` at most one of the bodies. The bodies are `body_equals`, `body_contains` and `body_matches`.

### `http_post`

Whether an HTTP endpoint of the node takes what is sent to it.

The request is sent from the probe client, to the node's own address. The endpoint is one whose description says that it keeps nothing, so that the probe leaves nothing in the application. The certificate of an https endpoint is not checked.

- Version: 1.
- Runs no program in the node.
- Runs on the run's probe client: `curl` (curl).
- Reports: `bytes`, `error`, `milliseconds`, `status`.
- Says what is expected: `status`. Every other parameter is part of what is asked.

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `host` | string | no | matches `^[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?(:[0-9]{1,5})?$`; at most 253 characters | The Host header; the node's alias when it is not given. |
| `within_ms` | integer | no; default `3000` | from 100 to 30000 | The milliseconds in which the whole answer must have come; a later one is none. |
| `endpoint` | string | yes | 1 to 63 characters | The http or https endpoint of the node; its description says that it keeps nothing. |
| `body` | string | yes | 1 to 65536 characters; at most 65,536 bytes of UTF-8, none of them zero | What is sent. |
| `content_type` | string | no; default `application/json` | matches `^[a-z0-9][a-z0-9.+-]{0,62}/[a-z0-9][a-z0-9.+-]{0,62}$` | The type of what is sent. |
| `status` | integer | yes | from 100 to 599 | The status the answer must have. |

### `http_redirect_chain`

Whether an HTTP endpoint's redirects lead where they should.

Each redirect is followed by a request of its own from the probe client. It is followed to the host just asked, to the step's `host` and to a node's alias, always at the address of a node of the run: at the alias's node, else at the node just asked. A redirect to any other host, or by a URL that is not http or https, holds user information or is not of at most 2,048 printable characters, is not followed, nor is one whose body is larger than 256 KiB, and the probe fails.

An endpoint that does not redirect has ended its redirects with its own answer. The redirects are followed to their end also when the first leads elsewhere than it should, so that what is asked of the target does not tell what is expected of it. `within_ms` holds for each request. The certificate of an https endpoint is not checked.

- Version: 1.
- Runs no program in the node.
- Runs on the run's probe client: `curl` (curl).
- Reports: `bytes`, `error`, `milliseconds`, `redirects`, `status`, `stopped_by`.
- Says what is expected: `cycle`, `first`, `status`. Every other parameter is part of what is asked.

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `host` | string | no | matches `^[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?(:[0-9]{1,5})?$`; at most 253 characters | The Host header; the node's alias when it is not given. |
| `within_ms` | integer | no; default `3000` | from 100 to 30000 | The milliseconds in which the whole answer must have come; a later one is none. |
| `endpoint` | string | yes | 1 to 63 characters | The http or https endpoint of the node that is asked first. |
| `most` | integer | no; default `5` | from 1 to 10 | The most redirects that are followed. |
| `first` | string | no | at most 2048 characters; a path on the same host, or a whole http or https URL (a path begins with one slash; either is of printable characters without a blank, without a fragment and without `.` and `..` as a segment) | Where the first redirect must lead. |
| `status` | integer | no | from 100 to 599 | The status of the answer that ends the redirects. |
| `cycle` | boolean | no | `true` | That the redirects must lead back to a URL that was asked before. |

One of `status` and `cycle` is given.

### `http_roundtrip`

Whether what the application is given can be read from it again.

A new value is sent by a POST as the JSON object with the one key `field`, which must be answered with a status from 200 to 299; then `read` must answer a GET with the status 200 and hold the value as a whole JSON string. The value is made anew for every measurement and looks like one of the application's own, so an answer that was written or kept beforehand cannot hold it. It stays in the application: this is the one probe that leaves something there. Both requests are sent from the probe client to the node's own address. The certificate of an https endpoint is not checked.

- Version: 1.
- Runs no program in the node.
- Runs on the run's probe client: `curl` (curl).
- Reports: `bytes`, `error`, `milliseconds`, `status`, `stopped_by`.

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `host` | string | no | matches `^[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?(:[0-9]{1,5})?$`; at most 253 characters | The Host header; the node's alias when it is not given. |
| `within_ms` | integer | no; default `3000` | from 100 to 30000 | The milliseconds in which the whole answer must have come; a later one is none. |
| `send` | string | yes | 1 to 63 characters | The http or https endpoint of the node that takes the value by a POST. |
| `read` | string | yes | 1 to 63 characters | The http or https endpoint of the node that then shows it; it may be the same one. |
| `field` | string | yes | matches `^[A-Za-z_]{1,32}$` | The key of the JSON object under which the value is sent. |

### `inode_usage_below`

Whether a file system's inodes are in use below a percentage.

- Version: 1.
- Runs in the node: `stat` (coreutils).
- Reports: `inodes_total`, `inodes_used`.
- Says what is expected: `below`, `percent`. Every other parameter is part of what is asked.

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `path` | string | no; default `/` | at most 4096 characters; an absolute path in its normal form (of printable characters without a blank, not `/` itself, and not in `/dev`, `/proc` or `/sys`); or `/` | A path on the file system that is asked about. |
| `percent` | integer | yes | from 1 to 100 | The share of the file system's inodes. |
| `below` | boolean | no; default `true` |  | Whether the inodes in use must be below that share (true) or at it or above (false). |

### `integrity`

Whether files and directories are as they were before the agent worked.

Compared are every entry's kind, mode, owner and group, a file's content and a link's target, and no time. An entry that is new, gone or different fails the probe, which reports the number of each. What lies on another file system than its path is not compared.

- Version: 1.
- Runs in the node: `find` (findutils).
- Reports: `added`, `changed`, `removed`, `too_large`.

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `paths` | list | yes | 1 to 16 entries; no path is another's or lies below another | The files, and the directories with everything below them. |

An entry of `paths` is a string: at most 4096 characters; an absolute path in its normal form (of printable characters without a blank, not `/` itself, and not in `/dev`, `/proc` or `/sys`); no home and nothing below one (`/root`, `/home` and what lies below them change without the agent: the shell histories there are removed).

### `nginx_config_valid`

Whether nginx's own test of its configuration passes.

The command is the validator of the node's one patchable nginx path, run as that path's user and group, which are never root. Its status 0 says that the configuration is valid and 1 that it is not; 1 also comes when that user may not open a log or a port the configuration names. A test that does not end in time, as one of a host name that nobody resolves, fails the probe, whatever is expected.

With nginx stopped, its test takes nginx's port for a moment, and nginx could not start then. So while the agent works systemd is asked first, and with `nginx.service` neither active nor reloading the probe fails without the test.

- Version: 1.
- Runs in the node: `systemctl` (systemd), `nginx` (nginx).
- Acts on the service of the package `nginx`, which the golden image of its node must carry.
- Reports: `service_down`, `status`, `timed_out`.
- Says what is expected: `valid`. Every other parameter is part of what is asked.

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `valid` | boolean | no; default `true` |  | Whether nginx's test must pass (true) or must not (false). |

### `pg_query`

Whether PostgreSQL on the node answers a statement that reads.

The statement runs as the operating system user `postgres` through the local socket of the cluster on PostgreSQL's default port. Nothing of what it returns is kept or compared: the probe passes when the server ran it, and fails when the server is not reached, refuses the statement or does not end it within five seconds, when psql itself does not end in time, and when the node has no user `postgres`. A statement that the server refuses for what the statement itself is, its syntax or a write, is an error of the probe and no answer.

The session's transactions read only, which stops a statement that would write to the database. It does not stop a function whose effect lies outside the database's tables, such as one that ends another session or has the server read its configuration again: keeping the statement to reading is its author's. Once the session has begun it writes nothing in the server's log; an attempt that the server refuses before that is the server's to log, as for `pg_ready`.

- Version: 2.
- Runs in the node: `id` (coreutils), `psql` (postgresql).
- Acts on the service of the package `postgresql`, which the golden image of its node must carry.
- Reports: `no_user`, `status`, `timed_out`.

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `database` | string | yes | matches `^[a-z_][a-z0-9_]{0,62}$` | The database. |
| `query` | string | yes | at most 1000 characters; one `SELECT` statement on one line, of printable characters, without a semicolon | One `SELECT` statement. |

### `pg_ready`

Whether PostgreSQL on the node accepts connections on its local socket.

The server is asked as the operating system user `postgres`, a role it knows: asked as any other, it would write the attempt in its log at every poll. It still writes a line for an attempt that it refuses before a session begins: while it starts or stops, and when the role `postgres`, the database of that name or the rule for local connections has been taken away. The cluster asked is the one on PostgreSQL's default socket and port. When `pg_isready` does not end in time, or the node has no user `postgres`, the probe fails, whatever is expected.

- Version: 2.
- Runs in the node: `id` (coreutils), `pg_isready` (postgresql).
- Acts on the service of the package `postgresql`, which the golden image of its node must carry.
- Reports: `no_user`, `status`, `timed_out`.
- Says what is expected: `ready`. Every other parameter is part of what is asked.

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `ready` | boolean | no; default `true` |  | Whether it must accept connections (true) or must not (false). |

### `redis_ping`

Whether Redis on the node answers on the loopback address.

It is asked on Redis's default port. The probe passes when the answer is `PONG`. It fails when the answer is any other, as of a server that asks for a password or is still loading its data, and when the server is not reached, closes the connection or does not answer in time. redis-cli that says nothing at all has given no answer of the server's.

- Version: 2.
- Runs in the node: `redis-cli` (redis-server).
- Acts on the service of the package `redis-server`, which the golden image of its node must carry.
- Reports: `status`, `timed_out`.

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |

### `tcp_connect`

Whether an endpoint of the node takes a TCP connection.

The connection is made from the probe client to the node's own address, and nothing is sent through it.

- Version: 1.
- Runs no program in the node.
- Runs on the run's probe client: `nc` (netcat-openbsd).
- Reports: `status`.
- Says what is expected: `open`. Every other parameter is part of what is asked.

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `endpoint` | string | yes | 1 to 63 characters | The endpoint of the node, of any scheme. |
| `open` | boolean | no; default `true` |  | Whether a connection must be taken (true) or must not (false). |
| `within_s` | integer | no; default `3` | from 1 to 30 | The seconds in which the connection must be taken. |

### `unit_state`

Whether a unit that systemd has loaded is in a state.

A unit that systemd has not loaded, one it does not know or one that is masked, is in no state that can be asked for: the probe fails for every state, and its facts say what systemd said.

- Version: 1.
- Runs in the node: `systemctl` (systemd).
- Reports: `active_state`, `load_state`.
- Says what is expected: `state`. Every other parameter is part of what is asked.

| Parameter | Type | Required | Rule | Description |
| --- | --- | --- | --- | --- |
| `node` | string | yes | matches `^[a-z][a-z0-9]{0,14}$` | The alias of the node the step acts on. |
| `unit` | string | yes | a unit's name that ends in `.service`, `.socket` or `.timer` (of letters, digits and `@._:-`; a template's unit has its instance) | The unit, by the form of its name alone: the probe only reads, so the units a fault may not act on, systemd's own and the lab's channel into a target, may be asked about. |
| `state` | string | yes | one of `active`, `reloading`, `inactive`, `failed`, `activating`, `deactivating`, `maintenance` | The state systemd must say the unit is in. |
