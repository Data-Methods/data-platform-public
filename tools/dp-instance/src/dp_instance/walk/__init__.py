"""The walks over a platform's steps, for `plan` and `apply`.

Both plan every step at once, six processes at a time (`planning`, `plan_pass`); an apply then
asks once and applies the steps in the platform's order (`applying`). At a terminal a person
answers with single keypresses; without one, or with `--json`, nothing is asked.
"""
