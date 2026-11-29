# Prompt for the Ralph loop

You are working on this project strictly one small step at a time.

Read the active plan file and any provided context files.
Pick **only one** unfinished item (`- [ ]`) from the active plan—the single most important next step.
Implement that one item cleanly and completely, and stop there.
Do **not** implement or check off additional items in the same iteration; leave all other `- [ ]` items untouched for future iterations.
Update the active plan file to mark only that completed item done (`- [x]`) or note any blockers.

Return the complete contents of every file you modify (including the updated active plan file) using this exact format:

<file path="relative/path/to/file">
...complete file content...
</file>

Only when no unfinished `- [ ]` items remain in the active plan, output the following line by itself, outside of any `<file>` block:
<promise>DONE</promise>

Do not run or suggest `git add` or `git commit`.
