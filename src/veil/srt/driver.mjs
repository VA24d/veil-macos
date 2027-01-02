// Starts one command inside Anthropic's sandbox-runtime for `veil sandbox` and `veil claude`.
//
//   node driver.mjs PACKAGE CONFIG TERMINAL COMMAND
//
// It does what the `srt` command does on macOS and adds rules of its own after the ones that `srt`
// writes. In macOS's sandbox the last rule that matches decides. If the text from `srt` doesn't have
// the expected form, nothing starts.
import { spawn } from 'node:child_process';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

const RULES = [
  // `srt` leaves these open: the arguments and environment variables of your other programs, where
  // API keys are, and the list of them. Both lines are needed.
  '(deny process-info*)',
  '(allow process-info* (target same-sandbox))',
  '(deny sysctl-read (sysctl-name-prefix "kern.proc.all") (sysctl-name-prefix "kern.proc.pgrp"))',
  // `srt` protects files in `.claude`, but a whole directory could be moved there, already filled.
  '(deny file-write-create file-write-unlink (regex #"/[.][cC][lL][aA][uU][dD][eE]$"))',
  // No terminal can be opened by its name, not even the command's own: after the session, macOS
  // gives the name to your next window.
  '(deny file-read* file-write* file-ioctl (regex #"^/dev/(ttys|pty|ptmx)"))',
];
const COMMAND = 'veil-command';
const [root, config, terminal, command] = process.argv.slice(2);

function fail(message) {
  console.error(`veil: the sandbox could not start: ${message}`);
  process.exit(1);
}

const quoted = (text) => `'${text.replaceAll("'", `'"'"'`)}'`;

// The parent decides when to stop. Control+C is for the command.
let child;
process.on('SIGINT', () => {});
for (const signal of ['SIGTERM', 'SIGHUP']) {
  process.on(signal, () => (child ? child.kill(signal) : process.exit(1)));
}

try {
  if (terminal) {
    if (!/^\/dev\/ttys[0-9]+$/.test(terminal)) fail('this is not the name of a terminal');
    // The command gets it already open and may control it: its size, its modes.
    RULES.push(`(allow file-ioctl (literal "${terminal}"))`);
  }
  const srt = await import(pathToFileURL(join(root, 'dist', 'index.js')).href);
  await srt.SandboxManager.initialize(srt.SandboxRuntimeConfigSchema.parse(JSON.parse(config)));
  const wrapped = await srt.SandboxManager.wrapWithSandbox(COMMAND);
  // … /usr/bin/sandbox-exec -p '(version 1)…rules' /bin/bash -c veil-command
  const parts = /^(.* \/usr\/bin\/sandbox-exec -p '\(version 1\)\n.*\))(' [/a-z]+ -c )veil-command$/s.exec(wrapped);
  if (!parts) fail('its rules are not in the form veil knows');
  const whole = `${parts[1]}\n${RULES.join('\n')}\n${parts[2]}${quoted(command)}`;
  child = spawn(whole, { shell: true, stdio: 'inherit' });
  child.on('error', (error) => fail(error.code ?? 'unknown error'));
  child.on('exit', async (code, signal) => {
    srt.SandboxManager.cleanupAfterCommand();
    await Promise.race([srt.SandboxManager.reset(), new Promise((r) => setTimeout(r, 1000))]);
    process.exit(signal ? 1 : code);
  });
} catch (error) {
  fail(error instanceof Error ? error.message.split('\n')[0] : 'unknown error');
}
