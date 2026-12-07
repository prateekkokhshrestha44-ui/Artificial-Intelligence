# Running code safely (Step 6)

`lattice/execution.py` lets the local agent run tests and scripts, and lets YOU verify work by running code.

    from lattice import Agent, Workspace, build_default_tools
    from lattice.execution import build_run_tools, console_command_approver, RunTests

    ws = Workspace("./project")
    tools = {**build_default_tools(ws), **build_run_tools(ws, approver=console_command_approver)}
    Agent(backend, tools, workspace=ws).run("Fix the failing tests", checks=[RunTests()])

Demo: `python scripts/fix_demo.py --cpu` (you approve each command; the tests decide success).

## What is enforced (each rule has a test)
* No shell: `;`, `&&`, `|`, `>` are plain text.
* Only `python script.py`, `python -m pytest ...`, `python -m unittest ...`. Never `-c`, `-m pip`, or any other program.
* Path arguments must stay inside the workspace; options that load other code (`-p`, `-c`, `--rootdir`) are refused.
* Workspace is the working directory; stdin is closed; a time limit kills the program AND its children;
  output is capped.
* Your API keys and other environment variables are not passed to the program.
* Approval is required by default and defaults to deny. A refused command never reaches the approver.

## The honest limit
An allowlist decides which command starts, not what the code does once running. A script the model wrote can read any
file your account can read and use the network. For your own projects on your own machine, keep approval on and read
each command. For anything else use `DockerRunner(image)`: no network, limited memory and CPU, only the workspace mounted
(the image needs Python and pytest). Its command line is tested; running it needs Docker, which has not been tried yet.

## Not exposed over the HTTP API (on purpose)
Running commands for remote callers needs real sandboxing per tenant. Until that exists, `/v1/tasks` has no `run_command`.
