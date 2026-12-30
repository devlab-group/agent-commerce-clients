import { existsSync, readFileSync, renameSync, writeFileSync } from 'node:fs';
import type { Attempt, AttemptStore } from '@devlab.group/agent-commerce-client';

// Keeps open payment attempts in a file, for one process at a time
export function fileAttemptStore(path: string): AttemptStore {
  let attempts = new Map<string, Attempt>(existsSync(path) ? JSON.parse(readFileSync(path, 'utf8')) : []);
  // Write the file first to leave memory unchanged if that fails
  const save = (next: Map<string, Attempt>) => {
    writeFileSync(`${path}.tmp`, JSON.stringify([...next]), { mode: 0o600 });
    renameSync(`${path}.tmp`, path);
    attempts = next;
  };
  return {
    get: (id) => attempts.get(id),
    values: () => attempts.values(),
    set: (id, attempt) => save(new Map(attempts).set(id, attempt)),
    delete: (id) => {
      const next = new Map(attempts);
      if (!next.delete(id)) return false;
      save(next);
      return true;
    },
  };
}
