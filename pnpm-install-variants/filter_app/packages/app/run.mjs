
import { compute } from '@exp/lib';
import ms from 'my-ms';
import postcss from 'postcss';
import nested from 'postcss-nested';
const css = postcss([nested()]).process('.a { .b { color: red; } }', { from: undefined }).css;
console.log(JSON.stringify({ odd: compute(3), ms: ms('1s'), css }));
