// The one place HTML-escaping lives. Anything that is not a hard-coded string — user, student,
// file, or AI text — must go through escapeHtml() before it is put into innerHTML or a template
// string that ends up in innerHTML (including inside attribute values, which is why quotes are
// escaped too).
function escapeHtml(value) {
    if (value === null || value === undefined) return '';
    return String(value)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

// Lets the Node-based test (backend/tests/test_security.py) load this same file.
if (typeof module !== 'undefined' && module.exports) {
    module.exports = { escapeHtml };
}
