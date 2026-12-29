import { existsSync, readFileSync, renameSync, writeFileSync } from 'node:fs';
import type { Attempt, AttemptStore } from '@devlab.group/agent-commerce-client';

// Keeps open payment attempts in a file, for one process at a time
export function fileAttemptStore(path: string): AttemptStore {
  const attempts = new Map<string, Attempt>(existsSync(path) ? JSON.parse(readFileSync(path, 'utf8')) : []);
  const save = () => {
    writeFileSync(`${path}.tmp`, JSON.stringify([...attempts]), { mode: 0o600 });
    renameSync(`${path}.tmp`, path);
  };
  return {
    get: (id) => attempts.get(id),
    values: () => attempts.values(),
    set: (id, attempt) => {
      attempts.set(id, attempt);
      save();
    },
    delete: (id) => {
      const open = attempts.delete(id);
      save();
      return open;
    },
  };
}
