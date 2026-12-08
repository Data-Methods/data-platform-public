"""The walk's two settings, which `plan`, `apply` and the initial deployment share.

A destroy or replacement asks a person whatever they say, unless `--approve-destroys` lets through
each one its plan names.
"""

# Whether the opening yes covers a plan made in a deferred step's turn: it does unless the plan
# destroys or replaces something, or it never does, so that each such plan is asked about.
ONLY_IF_DESTROYING = "only-if-destroying"
ALWAYS = "always"
ASK_AGAIN_FOR_DEFERRED_STEPS = ONLY_IF_DESTROYING

# What else an apply applies while a step of its plan is blocked behind a blocking check that
# didn't pass: nothing, or the ready and deferred steps around it. A check that fails in its
# turn ends the walk there under `NOTHING`, unless it is its component's last step, which holds
# no step back.
NOTHING = "nothing"
EVERYTHING_ELSE = "everything-else"
APPLY_WITH_BLOCKED_STEPS = NOTHING
