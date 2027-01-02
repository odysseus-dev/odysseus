// Runs without networking in an ephemeral container. Only /build is writable on the host.
import { execFileSync } from 'node:child_process';
import { cpSync } from 'node:fs';

execFileSync(process.execPath, [
  '/node_modules/vite/bin/vite.js', 'build', '--base', './', '--configLoader', 'runner', '--outDir', '/build/site'
], { cwd: '/workspace/frontend', stdio: 'inherit', timeout: 120000 });
cpSync('/workspace/backend', '/build/backend', { recursive: true, verbatimSymlinks: true });
