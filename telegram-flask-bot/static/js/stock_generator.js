"use strict";

document.getElementById("stock-generator").addEventListener("submit", function (event) {
    event.preventDefault();

    const input = document.getElementById("stock-credentials");
    const accounts = document.getElementById("stock-accounts");
    const status = document.getElementById("stock-generator-status");
    const generated = [];
    const lines = input.value.split(/\r?\n/);

    for (let index = 0; index < lines.length; index += 1) {
        const line = lines[index].trim();
        if (!line) continue;

        const match = line.match(/^([^\s@]+@[^\s@]+\.[^\s@]+)[\t ]+(\S+)$/);
        if (!match || match[1].includes("----") || match[2].includes("----")) {
            status.textContent = `Line ${index + 1}: enter an email and password separated by tabs or spaces. Passwords cannot contain whitespace or ----.`;
            input.focus();
            return;
        }

        for (let profile = 1; profile <= 5; profile += 1) {
            generated.push(`${match[1]}----${match[2]}----${profile}`);
        }
    }

    if (!generated.length) {
        status.textContent = "Enter at least one email and password.";
        input.focus();
        return;
    }

    const existing = new Set(accounts.value.split(/\r?\n/).map(line => line.trim()));
    const additions = generated.filter(item => {
        if (existing.has(item)) return false;
        existing.add(item);
        return true;
    });

    if (additions.length) {
        const separator = accounts.value && !accounts.value.endsWith("\n") ? "\n" : "";
        accounts.value += separator + additions.join("\n");
        accounts.dispatchEvent(new Event("input", { bubbles: true }));
    }

    const skipped = generated.length - additions.length;
    status.textContent = `${additions.length} profiles added.${skipped ? ` ${skipped} duplicate profiles skipped.` : ""} Click Update Accounts to save.`;
    input.value = "";
});
