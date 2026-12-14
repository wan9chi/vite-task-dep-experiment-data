
import createDebug from 'debug';
import path from 'node:path';
export const d = createDebug(path.basename('/a/b'));
