# Horizontal scaling: build it, as ruled 2026-12-29

Decision document for the task `SO-decide`. It restates the decision record below; the record in the event log is the source of truth (`ddflow decision show D-scale-out`).

## D-scale-out: Horizontal scaling: build it, as ruled 2026-12-29

status **accepted** · decided by operator · recorded by Monster3-ddflow-7267fe · supersedes D-scale-out-proposal

**Decision.** Build horizontal scaling (hub plus thin outbound-only nodes), all stages approved. Test results from a model-less node may count toward a required check, with random re-runs on the hub. A node is a paired executor started by the operator; the hub may accept secured non-loopback connections; the node program may start at boot; an expired node grant is re-granted automatically. Nodes get model access by API or cloud keys under a spend ceiling (amount not yet set; lane cap stays 8). Hub orders replace git tags as signals. The hub may keep a backup copy of the event log. Records support several repositories per project from the start.

Governs: `ddflow/services/swarm/**`

## Questions and answers

The operator answered in chat; each answer is attested from the transcript unless the row says otherwise.

| # | Question | Answer | Record |
|---|---|---|---|
| 1 | Go or no go, despite the pause on new phases | Approve all stages now | Q51dec2d9ac |
| 1 | Where the hub runs | "In principle on separate machine but for tests we shall test on this machine" | Q4d90491f84, answered in the operator's own words and therefore not attested; verbatim in session prompt event e5bedfd69eb3fd8dae9cf10cf; D-scale-out-hub-host |
| 2 | May results from a machine without a model count toward a required check | Yes, with random re-runs | Q4f4f4ee68d |
| 3 | Paired executor, secured network connections, node program at boot, automatic re-grant of an expired job | Allow them in the design | Q7e17aab4d0 |
| 3 | May the lander run by itself | Merge by itself when all checks pass | Q551bb8ea67; D-scale-out-lander |
| 4 | Model access for remote machines | API or cloud keys, with a spend ceiling | Q14a632a2fd |
| 4 | Spend ceiling and lane cap | Keep lane cap 8, no spend until I set one | Q622f0d8ac6 |
| 5 | Hub orders instead of git tags as signals | Use hub orders | Q69183584c0 |
| 6 | May the hub keep a backup copy of the event log elsewhere | Yes, allow a backup copy | Q01ddc4c509 |
| 7 | Restrict the release environment and protect tags | Yes, file a task for it | Q9b41aa105d; task SO-release-protect |
| 8 | One repository per project first | Several from the start | Qb6f1dc3765 |

## What this means for the design

- A separate hub host is allowed from the start: nothing may assume that the hub, the operator's session and the project checkout share a machine, a filesystem or a user. Tests and pilots run on this machine.
- The lander lands on local main without a person once every required check of the merged result has passed. It never pushes.
- Unchanged: the log in git stays the source of truth (D-remote-local-source-of-truth-2026-11-25), and so do the swarm answers (D-swarm-answers).
- The scale-out tasks keep a low priority, behind the current work.
