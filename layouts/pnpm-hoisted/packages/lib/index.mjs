
import createDebug from 'debug';
import isOdd from 'is-odd';
export function compute(n) {
  const dbg = createDebug('exp:lib');
  dbg('checking', n);
  return isOdd(n);
}
