// Alpine.js — build CSP (não usa eval/new Function, compatível com CSP sem
// 'unsafe-eval'). Componentes registram-se via evento "alpine:init".
import Alpine from '@alpinejs/csp';

window.Alpine = Alpine;
export default Alpine;
