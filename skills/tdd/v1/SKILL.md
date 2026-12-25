# Test first

For each piece of behaviour, in turns:

1. **One test that fails.** It says in its name what has to be so, and asks for it the way a caller would. Run it. It has to fail because the behaviour is not there, and not because of a slip in the test: read the message.
2. **Just enough code.** Nothing yet for the next test.
3. **All tests that this can touch, green.** Then put the code in order, without a change of what it does, and run them again.

- A fault gets its test before it gets its correction: the test shows the fault first.
- Test what comes out, or what stays behind. A test that only repeats how the code is written goes red with every improvement and finds no fault.
- Look for the edges: nothing, one, too many, twice, at the same time, in the middle of a failure, and what must not be possible.
- Expected values come from the ticket or are worked out by hand, never copied from what the code gives.
- A test that passes at once has shown nothing yet. Break the code for a moment, and see the test notice it.
- A test that fails now and then has a cause. Find it. Do not repeat it until it passes, and do not make it wait longer without knowing for what.
- Never delete, skip or loosen a test to get to green. If a test is wrong, say why, and change it on its own.
