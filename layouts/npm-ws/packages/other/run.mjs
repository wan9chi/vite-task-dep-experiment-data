
import postcss from 'postcss';
import nested from 'postcss-nested';
import pc from 'picocolors';
console.log(pc.green(postcss([nested()]).process('.x { .y {} }', { from: undefined }).css));
