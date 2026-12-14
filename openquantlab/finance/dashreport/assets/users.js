(() => {
  const api = "/dash-financial-report/_users";
  const mounted = new WeakSet();
  const shanghaiTime = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Shanghai",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  });

  function localExpiry(value) {
    if (!value) return "";
    const parts = Object.fromEntries(shanghaiTime.formatToParts(new Date(value)).map(({type, value}) => [type, value]));
    return `${parts.year}-${parts.month}-${parts.day}T${parts.hour}:${parts.minute}`;
  }

  async function request(path = api, options = {}) {
    const response = await fetch(path, {
      credentials: "same-origin",
      cache: "no-store",
      ...options,
    });
    if (response.ok) return await response.json();
    if (response.status === 401 || response.status === 403) {
      throw new Error("Your session does not have access to manage users.");
    }
    const payload = await response.json().catch(() => ({}));
    if (typeof payload.detail === "string") {
      throw Object.assign(new Error(payload.detail), {status: response.status});
    }
    if (response.status === 422) throw new Error("Check the username, password, and expiry.");
    throw new Error("The users service is unavailable. Try again.");
  }

  function mount(page) {
    mounted.add(page);
    const get = id => page.querySelector(`#users-${id}`);
    const add = get("add");
    const list = get("list");
    const listStatus = get("list-status");
    const retry = get("retry");
    const notice = get("notice");
    const editor = get("editor");
    const form = get("form");
    const save = get("save");
    const cancel = get("cancel");
    const formError = get("form-error");
    const passwordHelp = get("password-help");
    const enabledOption = get("enabled-option");
    const deleteDialog = get("delete-dialog");
    const deleteCancel = get("delete-cancel");
    const deleteConfirm = get("delete-confirm");
    const deleteError = get("delete-error");

    function field(name, options) {
      const input = Object.assign(document.createElement("input"), {
        id: `users-${name}`,
        ...options,
      });
      get(`${name}-field`).appendChild(input);
      return input;
    }

    const username = field("username", {
      type: "text", required: true, maxLength: 128,
      autocomplete: "off", spellcheck: false,
    });
    username.setAttribute("autocapitalize", "none");
    const password = field("password", {
      type: "password", maxLength: 1024, autocomplete: "new-password",
    });
    password.setAttribute("aria-describedby", passwordHelp.id);
    const expiry = field("expiry", {type: "datetime-local"});
    expiry.setAttribute("aria-describedby", "users-expiry-help");
    const enabled = field("enabled", {type: "checkbox"});

    let users = [];
    let editing = null;
    let returnFocus = add;
    let deleteTarget = null;
    let deleteTrigger = null;

    function openEditor(user, trigger) {
      if (save.disabled) return;
      editing = user;
      returnFocus = trigger;
      notice.textContent = "";
      formError.textContent = "";
      get("editor-title").textContent = user ? "Edit user" : "Add user";
      get("password-label").textContent = user ? "New password" : "Password";
      passwordHelp.textContent = user
        ? "Leave blank to keep the current password."
        : "Password is required.";
      enabledOption.hidden = !user;
      username.value = user?.username ?? "";
      password.value = "";
      password.required = !user;
      expiry.value = localExpiry(user?.expires_at);
      enabled.checked = user?.enabled ?? true;
      editor.hidden = false;
      username.focus({preventScroll: true});
      editor.scrollIntoView({block: "nearest"});
    }

    function closeEditor() {
      editing = null;
      form.reset();
      formError.textContent = "";
      editor.hidden = true;
    }

    function renderUsers() {
      list.replaceChildren();
      for (const user of users) {
        const row = document.createElement("li");
        const content = document.createElement("div");
        const title = document.createElement("strong");
        title.textContent = user.username;
        const meta = document.createElement("p");
        const state = !user.enabled ? "Disabled" : Date.parse(user.expires_at) <= Date.now() ? "Expired" : "Enabled";
        const expiration = user.expires_at ? localExpiry(user.expires_at).replace("T", " ") + " UTC+8" : "No expiry";
        meta.textContent = `${state} · ${expiration}`;
        content.append(title, meta);

        const edit = document.createElement("button");
        edit.type = "button";
        edit.className = "btn";
        edit.textContent = "Edit";
        edit.setAttribute("aria-label", `Edit ${user.username}`);
        edit.addEventListener("click", () => openEditor(user, edit));
        const remove = document.createElement("button");
        remove.type = "button";
        remove.className = "btn users-delete";
        remove.textContent = "Delete";
        remove.setAttribute("aria-label", `Delete ${user.username}`);
        remove.addEventListener("click", () => {
          if (save.disabled || deleteTarget) return;
          deleteTarget = user;
          deleteTrigger = remove;
          get("delete-username").textContent = user.username;
          deleteDialog.showModal();
          deleteCancel.focus();
        });
        const actions = document.createElement("div");
        actions.className = "users-actions";
        actions.append(edit, remove);
        row.append(content, actions);
        list.appendChild(row);
      }
      listStatus.textContent = users.length ? "" : "No dashboard users yet.";
    }

    async function loadUsers() {
      retry.hidden = true;
      listStatus.textContent = "Loading users…";
      try {
        const data = await request();
        users = data.users;
        renderUsers();
        add.disabled = false;
      } catch (error) {
        listStatus.textContent = error.message;
        retry.hidden = false;
      }
    }

    retry.addEventListener("click", loadUsers);
    add.addEventListener("click", () => openEditor(null, add));
    cancel.addEventListener("click", () => {
      closeEditor();
      (returnFocus.isConnected ? returnFocus : add).focus();
    });
    deleteDialog.addEventListener("cancel", event => {
      if (deleteConfirm.disabled) event.preventDefault();
    });
    deleteDialog.addEventListener("close", () => {
      deleteError.textContent = "";
      (deleteTrigger?.isConnected ? deleteTrigger : add).focus();
      deleteTarget = deleteTrigger = null;
    });
    deleteCancel.addEventListener("click", () => deleteDialog.close());
    deleteConfirm.addEventListener("click", async () => {
      if (!deleteTarget || deleteConfirm.disabled) return;
      const {id, username} = deleteTarget;
      deleteConfirm.disabled = deleteCancel.disabled = true;
      deleteConfirm.textContent = "Deleting…";
      deleteError.textContent = "";
      try {
        await request(`${api}/${encodeURIComponent(id)}`, {method: "DELETE"}).catch(error => {
          if (error.status !== 404 || error.message !== "User not found.") throw error;
        });
        users = users.filter(user => user.id !== id);
        if (editing?.id === id) closeEditor();
        renderUsers();
        deleteDialog.close();
        notice.textContent = `${username} deleted.`;
      } catch (error) {
        deleteError.textContent = error.message;
      } finally {
        deleteConfirm.textContent = "Delete user";
        deleteConfirm.disabled = deleteCancel.disabled = false;
      }
    });
    form.addEventListener("submit", async event => {
      event.preventDefault();
      if (save.disabled) return;
      const existing = editing;
      const previousExpiry = existing?.expires_at ?? null;
      const expiresAt = expiry.value === localExpiry(previousExpiry)
        ? previousExpiry
        : expiry.value ? `${expiry.value}+08:00` : null;
      const data = {
        username: username.value.trim(),
        expires_at: expiresAt,
        password: password.value || null,
      };
      if (existing) data.enabled = enabled.checked;
      save.disabled = cancel.disabled = true;
      formError.textContent = "";
      try {
        const body = JSON.stringify(data);
        const route = existing ? `${api}/${encodeURIComponent(existing.id)}` : api;
        const {user} = await request(route, {
          method: existing ? "PUT" : "POST",
          headers: {"Content-Type": "application/json"},
          body,
        });
        users = existing ? users.map(record => record.id === user.id ? user : record) : [...users, user];
        closeEditor();
        renderUsers();
        notice.textContent = existing ? "User updated." : "User added.";
        add.focus({preventScroll: true});
        notice.scrollIntoView({block: "nearest"});
      } catch (error) {
        formError.textContent = error.message;
      } finally {
        password.value = "";
        save.disabled = cancel.disabled = false;
      }
    });
    loadUsers();
  }

  window.dash_clientside = Object.assign({}, window.dash_clientside, {
    reportUsers: {
      mount(id) {
        const page = document.getElementById(id);
        if (page && !mounted.has(page)) mount(page);
        return window.dash_clientside.no_update;
      },
    },
  });
})();
