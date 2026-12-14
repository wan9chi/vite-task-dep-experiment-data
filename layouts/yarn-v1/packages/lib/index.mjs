import createDebug from 'debug'; import isOdd from 'is-odd'; export const compute = n => { createDebug('exp:lib')('c', n); return isOdd(n); };
