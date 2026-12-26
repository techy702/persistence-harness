# Persistence Harness for Windows

A program that lets an AI model go on by itself, with a memory of what it does. The
model runs on your own PC. You can also use a cloud model, with a key of your own,
with your ChatGPT plan or through your own Claude Code. You can write to it, watch
it and stop it. If you wish, it gets a computer of its own inside your PC, with
internet access.

![Live view: its thoughts, and a message that waits](app/docs/how-to/pictures/live-view.png)

**Download:** the installer is on the
[releases page](https://github.com/bricehoehn/persistence-harness/releases).

## What the PC needs

- Windows 11.
- **You do not have to download a model.** Use one that you have already, or a server that
  runs one on your PC. Setup then downloads about 1 to 2 GB.
- If you want one of the models that setup offers, that is about 26 to 35 GB more.
- Its own computer is your choice, too. It is about 4 GB more to download, and takes 10 GB
  of disk space or more.

## What it uses

It depends on the model you choose.

- **The program itself:** about 0.8 GB of memory.
- **A cloud model:** none on your PC. It costs money at its provider.
- **A model on your PC:** about as much as its file is big, shared between the graphics card
  and the memory of the PC, plus some room for its context. A model with 1 billion
  parameters takes 1 to 2 GB. The models of the list take about 26 to 36 GB.
- **Its own computer, if it has one:** the memory you give it, at least 1 GB.

Measured with a model of 35 billion parameters and a context of 128,000 tokens, on
a PC with 64 GB of memory and an NVIDIA card with 12 GB: the card was full, and it
wrote about 75 to 85 tokens a second.

If a model is too big for your PC, the program says so before you add it.

## What you can do with it

- Read its thoughts as they come, and see the screen of its computer.
- Write to it, dictate, and send files of any kind. It can send you files back.
- Choose whether it knows of messages from the start, after your first one, or
  never.
- Save a checkpoint at any time, and take the run back to it.
- Switch its internet off and on.
- Use the models of the list, or a model file of your own.
- Use a cloud model of Claude, OpenAI, Google, xAI, DeepSeek, Mistral or OpenRouter, or
  one at another address. With a key, a daily limit is on from the start.
- Use your Claude plan through the Claude Code that you installed and signed in to.
  Read [Help](app/docs/HOW-TO.md#how-do-i-use-my-claude-plan) first, also on Anthropic's rules.
- Choose the model, the context size, and how much of your PC its own computer gets. You
  can change all of them later, while the run is stopped.
- See the time, tokens, messages and tools of a run in numbers and graphs, and compare
  your runs.
- Use it from your phone or another computer, through Tailscale.

![The page of a new run](app/docs/how-to/pictures/new-run.png)

## Installing

1. Download the file that ends in "setup.exe" from the
   [releases page](https://github.com/bricehoehn/persistence-harness/releases) and
   open it. It needs no administrator rights.
2. Windows may show a blue box, "Windows protected your PC", because the
   installer is not signed. Click "More info", then "Run anyway", if you trust
   where the file came from. PCs with Smart App Control switched on block parts of
   the program. Do not switch that protection off for this.
3. The program opens with one page. The model, the drive and the AI's own
   computer are set for your PC already. The page lists every download with its
   size, maker and licence.
4. Read the terms, tick the box and click "Download ... and install". Nothing is
   downloaded before. Windows may ask once for an administrator; the program says
   why before it does.
5. You can close the window meanwhile. A notification says when it is ready. Then
   click "Start".

Have a model file already? Click "Use my own model" on that page. What is
there is not downloaded again. Answers to other questions are in
[Help](app/docs/HOW-TO.md), which is also in the program.

## Safety, in plain words

- The model is an AI. It can be wrong.
- With its own computer it acts on its own: it can open websites and send
  messages. That goes out through your internet connection, and you are
  responsible for it.
- Its computer is separated from your files and cannot reach your home network.
  That lowers the risk. It does not remove it.
- There is a Stop button and an emergency stop. The emergency stop ends all runs
  that are working on the PC. Stopping cannot undo what was already done.
- Your runs are kept on your PC, unencrypted. With a model on your PC the program
  sends your messages and its thoughts to nobody. With a cloud model, all that the
  model reads, thinks and does goes to its provider, who keeps it by its own rules.
- The program sends no usage statistics to its author. See [privacy](app/docs/PRIVACY.md).

## macOS setup

This copy can run on a Mac with Apple silicon. There is no virtual machine on the Mac.
The model's commands run in a sandbox. The Windows installer and the Windows virtual
machine are unchanged.

What the Mac needs:

- macOS on Apple silicon, with Homebrew.
- Python 3.12 or newer.
- A local model server that speaks the OpenAI API. The default is oMLX at
  `http://127.0.0.1:8000/v1`. The harness calls that server itself.
- For the sandbox user, an administrator once. After that, a run does not ask for a password.

Install, from the folder of this copy. Start oMLX first, and leave it running.
If oMLX asks for a key, set it in the environment. It is sealed for this account
and is not written in plain text.

```
chmod +x macos/*.sh
macos/setup-sandbox.sh
export HARNESS_MODEL_API_KEY='the key oMLX asks for'
PERSISTENCE_BACKEND=openai-local PERSISTENCE_BASE_URL=http://127.0.0.1:8000/v1 macos/install.sh
```

If `PERSISTENCE_MODEL` is not set, install reads `GET /v1/models`. One model is
used as it is. Several models are listed, and install stops until one id is named:

```
PERSISTENCE_BACKEND=openai-local PERSISTENCE_BASE_URL=http://127.0.0.1:8000/v1 PERSISTENCE_MODEL='the id from /v1/models' macos/install.sh
```

`install.sh` writes `place.txt`, makes a Python environment, and makes a life in
`~/Library/Application Support/Persistence Harness/life`. It does not download a model
and does not need `llama-server` or a `.gguf` file in this mode.
The harness calls `http://127.0.0.1:8000/v1`. The sandbox is refused that port on
every address of this Mac, including the LAN, Thunderbolt and Tailscale.
The context is `PERSISTENCE_CONTEXT` when that is set, otherwise
`loaded_context_length` when the server reports it, otherwise 32768.

A `.gguf` file with `llama-server` is still possible:

```
PERSISTENCE_BACKEND=llama PERSISTENCE_MODEL="/Volumes/LLM Models/your-model.gguf" macos/install.sh
```

Ollama can be used the same way as any other local OpenAI server:

```
PERSISTENCE_BACKEND=ollama PERSISTENCE_MODEL='the tag' macos/install.sh
```

Start, stop, and remove:

```
macos/start.sh
macos/stop.sh
macos/emergency-stop.sh
macos/uninstall.sh
```

`start.sh` loads a launchd job. That job starts the life again after a crash.
A stop by hand is not started again. The window listens on `127.0.0.1` only.
The address, with the window's key, is printed in
`~/Library/Application Support/Persistence Harness/logs/launchd.out`.

The phone, or another computer, uses Tailscale, the same way as on Windows.
Tailscale must already be installed and signed in. Then:

```
macos/remote-on.sh
macos/remote-off.sh
```

`remote-on.sh` prints a one-time address. The window itself stays on `127.0.0.1`.

Check the sandbox limits:

```
.venv/bin/python macos/selftest.py
```

The self-test asks the proxy to refuse `192.168.0.0/16`, `10.0.0.0/8`,
`100.64.0.0/10`, `169.254.0.0/16` and loopback, and to allow a public address
while the internet switch is on. It also reads every address of this Mac and
asks the proxy to refuse port 8000 on each of them, so a model server that
listens on the LAN, Thunderbolt or Tailscale stays out of the sandbox.
On a Mac it also looks for `sandbox-exec`.
Remove the sandbox user with `macos/teardown-sandbox.sh`.

Dictation uses `whisper-cli` or `whisper` when one of them is installed.
The Windows updater does not run on the Mac.

## Licence

Apache License 2.0, free of charge. Copyright 2026 Brice Hoehn. Parts made by others
keep their own licences: [third-party notices](app/docs/THIRD-PARTY.md).

## Not tried yet

It was tried on one PC, with Windows 11 and a 12 GB NVIDIA card. Among what nobody
has tried:

- other graphics cards, PCs without one, and smaller PCs
- the program on a real phone
- cloud models with a key of your own. They were tested with stand-ins on the PC only
- the examples for engines and servers of your own

A model file of your own (.gguf, with llama.cpp) was tried and worked.

## Updating

The program looks for new versions here, tells you when there is one, and installs it
when you click "Update now". Your runs, models and settings stay. You can switch the
looking off under "Settings", "Application".

Versions 1.0.0 and 1.1.0 do not look. For those, download the newer installer from the
[releases page](https://github.com/bricehoehn/persistence-harness/releases) and open it.

## Help

Questions and faults: https://github.com/bricehoehn/persistence-harness/issues
(public).

**A security fault:** report it privately. Open
https://github.com/bricehoehn/persistence-harness, click "Security", then "Report
a vulnerability". If that button is not there, open an issue that says only that
you found a security fault, and ask for a private way to send the details. Never
put details of a security hole, or private data, into a public issue.
