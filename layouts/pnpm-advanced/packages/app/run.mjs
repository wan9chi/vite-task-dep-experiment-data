
import isOdd from 'is-odd';
import debug from 'debug';
import postcss from 'postcss';
import nested from 'postcss-nested';
import lf from 'local-file-pkg';
import ll from 'local-link-pkg';
console.log(isOdd(3), typeof debug, postcss([nested()]).process('.a{.b{}}', {from:undefined}).css, lf, ll);
