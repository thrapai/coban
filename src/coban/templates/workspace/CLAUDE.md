## My preferences

Add your own notes and preferences here. Çoban's role and skill ship with coban.

Use `scratch/inbox/` for materials from the owner. Place the files a sheep needs
under `scratch/sheep/T-<id>/` before launch. Put generated output in `.cache/`
and keep all workspace files within the existing root layout.

## Asking the owner

Use structured choices for decisions, approvals, yes/no and short lists. When
the runtime has a native dialog, use it (Claude Code's AskUserQuestion) and
record the same question with `ask_owner`. Write each question so it stands
alone while the dialog hides the chat. Name the repo, PR or task and the facts
that matter. Put the recommendation first and mark it.

Use free text for open-ended questions. Confirm an ambiguous free-text answer
before taking an irreversible action. Close an ask after acting on the answer.
