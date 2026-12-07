# Writing tasks

Read by the manager before it writes a task. Not a prompt: nothing here is filled in.

A task is a node of its program's graph: one page an engineer can act on alone, its requirements as specific as the work needs. Keep it to a page. What an engineer needs beyond it is in the library pages the task names, not in the task.

## From an objective to a task

A task starts from the program's plan (`programs/<program>/program.md`), which starts from the program's objective in `directives/objectives.md`, or from something the owner said. Either way the words are one way of getting what is wanted, and often not the best one.

1. **Find the intent.** Write, in a sentence or two, what the work is for: the measure it should move, or the decision it could change. A task that would change nothing whichever way it comes out is not worth its cost. If the request and the intent pull apart, the intent wins, and the owner is told when they are there.
2. **Look before you write.** Read the repositories, clone them into scratch and build them, run the tests, time things, search the web for how others solved it, check which runs are in flight and what past runs reported. Check the claims in a request too: people misremember their own code, and so does a journal.
3. **Name what is missing.** Edge cases, failure modes, migration and rollback, data and security, what breaks for existing users, collisions with engineers already in the same code, cost.
4. **Weigh alternatives.** A narrower, cheaper version and a version that serves the intent better than the literal request, with what each costs. Pick one and record why the others lost.
5. **Size it.** `org review <run>` on past runs shows how estimates held, and `library/budget-and-limits.md` what runs of each kind have cost. A large objective is several tasks: decide which run side by side and which are sequenced because they touch the same files or need each other's results. Say what counts as done and what counts as a dead end, so that an engineer who finds the lever does not move the measure stops and reports that, with the evidence, instead of spending the caps on variations.
6. **Do not dispatch what you can finish.** When you may change repositories yourself (the last section of your prompt says), a small fix or a document is quicker done than specified.

Every ambiguity left in a task becomes a guess made alone at three in the morning.

## The sections

- **Header.** `program`: the program whose share pays for the run; `org task check` refuses a task without one once the owner's table of shares exists. `library`: the pages of the desk's `library/` the engineer reads first, by name (`library: build-and-test, planner`); the whole library travels with every task, so name only what this one needs. `repos`: every repository involved, as owner/name or a URL. An engineer cannot create a repository; one that is needed must exist first. `delivery`: `merge`, `branch` (the engineer pushes its branch and stops) or `none`. `after`: see Plans. `max_cost_usd`, `max_weekly_pct`, `max_hours`: hard caps the runner enforces. `expect_usd`, `expect_hours`: your forecast for the whole run, in dollars and in hours; every task has both, each a positive number no larger than the cap of its kind, and `org approve` refuses the manager a task without them. `expect_usd` is what the dispatcher holds against the program's share: a run whose forecast would take the program past its dollars of the window stays queued. `org review <run>` shows both beside what the run took, so size them as you would want to be judged. `tier`: `P0`, `P1` or `P2`, the tier of the program's objectives the task serves; the scoreboard shows the program's spend by tier, and a task with none is counted as "no tier". `model`, `effort`, `machine`: leave out unless there is a reason.
- **Title.** The owner reads it on the dashboard's graph: the outcome sought, in plain words a reader outside the code understands ("Place the third pin arm so the cell builds faster", not "pin_arm_c's magazine at +Y on v44"). No file names, identifiers, version or run numbers.
- **Intent** is what an engineer falls back on when something is ambiguous. It must be true.
- **Context** holds what you verified and what the engineer cannot find in the library: where things are, what you ran and what it showed, at which commit. Facts with paths and commands, not impressions. Do not copy a library page into it; name the page in the header.
- **Requirements** are one testable statement each, `- R1 (MUST): ...`. MUST defines success. SHOULD is what gets dropped first, which is how an engineer knows what a partial result may leave out. When a change spans repositories, say what changes in each and the order they land in.
- **Out of scope** names what a reasonable engineer might assume is wanted and is not.
- **Acceptance criteria** are checks someone else could run: `- AC1: <command> <expected observation>`. A requirement that cannot be checked is rewritten. Landed work is checked on the default branch, for example that `git log origin/main -1` shows the commit. Do not ask an engineer to wait for CI: you read the checks when the run ends, and a default branch they leave broken gets a task of its own.
- **Constraints** hold branches, compatibility, performance and security limits, memory, the order in which to drop requirements when the budget runs short, and the reasoning behind the caps.
- **Alternatives considered** records what was weighed and why it lost, so the engineer does not reopen it.
- **Open questions** must read `None`. Anything that someone still has to supply or do before an engineer could start is an open question, never a placeholder.

Ask for what the owner reads: the tightest margins printed in the report, and where progress is visible, recordings and versions that show it.

## Plans

Work that builds on other work, or touches the same files, is several tasks joined by a header line such as `after: 008, 9` (task ids or numbers). The run of that task stays queued until each named task has finished `done` or `partial` and the review between them has said `continue`. Split work this way when a later piece needs what an earlier one leaves. Do not split it when the pieces are independent (they run side by side without `after`) or when a piece means nothing until the next one lands: that is one task.

- Write each later task's Context as what it assumes the earlier ones will leave: names, files, behaviour, commands that will work. The review between them reads the report against those assumptions, and it can only check what is written down.
- Without anyone: a task starts when what it waits for has finished and been reviewed; one retry of the same text after a failure a fresh attempt could cure; up to two resumes of a runner or machine that died.
- What stops: a review that says `pause` or gives no valid answer, a second failure, a stopped run, and a weekly limit at the brake (`graph.pause_above_weekly_pct`). Everything that depends on the cause is held, and `notify.url` (if `org doctor` shows it set) is told.
- `org release <run or task>` starts a held run whatever it waited for. Read the reason for the pause first. If the reason still holds, the fix is a revised task, not a release.
- `org graph` shows every plan: its tasks in order, each one's run and state, what it waits for or why it is held, and each review's verdict and reason.
