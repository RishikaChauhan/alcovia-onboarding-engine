const { createApp } = Vue;

const STAGES = {
  AWAITING_PARENT_FORM: "Parent form",
  AWAITING_APP_LOGIN: "App install / login",
  IN_APP_ONBOARDING: "In-app onboarding",
  ACTIVE: "Active",
};
const uuid = () => (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random());
const tz = "Asia/Kolkata";
const fmtShort = new Intl.DateTimeFormat("en-IN", { timeZone: tz, day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", hour12: false });
const fmtLong = new Intl.DateTimeFormat("en-IN", { timeZone: tz, weekday: "short", day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });

const NAMES = ["Aarav", "Diya", "Kabir", "Myra", "Vihaan", "Anika", "Reyansh", "Saanvi", "Ishaan", "Kiara"];
const SURNAMES = ["Sharma", "Iyer", "Khan", "Patel", "Reddy", "Gupta", "Nair", "Singh"];
function randomStudent() {
  const s = SURNAMES[Math.floor(Math.random() * SURNAMES.length)];
  const n = NAMES[Math.floor(Math.random() * NAMES.length)];
  const num = () => "98" + String(Math.floor(10000000 + Math.random() * 89999999));
  return {
    student_name: `${n} ${s}`, parent_name: `Mrs. ${s}`, parent_phone: num(),
    parent_email: `${s.toLowerCase()}.${n.toLowerCase()}@example.com`, student_phone: num(),
    deliveries: 1, request_id: uuid(),
  };
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    ...opts,
    headers: { "Content-Type": "application/json", "X-Admin-Token": localStorage.getItem("adminToken") || "admin", ...(opts.headers || {}) },
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  if (res.status === 401) {
    const t = prompt("Admin token?");
    if (t) { localStorage.setItem("adminToken", t); return api(path, opts); }
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || res.statusText);
  return data;
}

const app = createApp({
  data() {
    return {
      tabs: [
        { id: "pipeline", label: "Pipeline" }, { id: "attention", label: "Needs attention" },
        { id: "outbox", label: "Outbox" }, { id: "config", label: "Config" },
        { id: "tree", label: "Question tree" }, { id: "simulator", label: "Simulator & metrics" },
      ],
      tab: "pipeline", students: [], stageCounts: {}, stageFilter: null, search: "",
      clockInfo: null, attention: null, outbox: [], providerLog: [], outboxView: "ours", outboxStatus: "",
      cfg: null, treeText: null, treeVersion: null, treeNote: "", treeErrors: [],
      preview: null, previewAnswers: {}, previewText: "", previewMulti: [],
      payForm: randomStudent(), trialForm: randomStudent(), metrics: null,
      detail: null, contact: {}, resendOpts: { ignore_quiet_hours: false, rotate_link: false, request_id: uuid() },
      toast: null,
    };
  },
  computed: {
    totalStudents() { return Object.values(this.stageCounts).reduce((a, b) => a + b, 0); },
    filteredStudents() {
      const q = this.search.toLowerCase();
      return this.students.filter((s) => (!this.stageFilter || s.stage === this.stageFilter) &&
        (!q || [s.name, s.parent_name, s.parent_phone].join(" ").toLowerCase().includes(q)));
    },
    attentionCount() {
      const a = this.attention;
      if (!a) return 0;
      return a.failed_sends.length + a.stuck_students.length + a.inactive_students.length + a.invalid_triggers.length + a.failed_jobs.length;
    },
  },
  watch: {
    tab() { this.refresh(true); },
    outboxStatus() { this.loadOutbox(); },
  },
  methods: {
    stageLabel: (s) => STAGES[s] || s,
    fmt: (iso) => (iso ? fmtShort.format(new Date(iso)) : "—"),
    fmtFull: (iso) => fmtLong.format(new Date(iso)),
    dur(h) { return h < 1 ? `${Math.round(h * 60)}m` : h < 48 ? `${h.toFixed(1)}h` : `${(h / 24).toFixed(1)}d`; },
    factLabel: (k) => ({ enrolled_at: "Paid / trial", form_submitted_at: "Form submitted", app_link_opened_at: "Install link opened", first_login_at: "First app login", onboarding_completed_at: "Onboarding done", last_activity_at: "Last activity" }[k] || k),
    jobLabel(j) {
      if (j.kind === "reminder") return `Reminder #${j.payload.n} (${this.stageLabel(j.payload.stage)})`;
      if (j.kind === "send_notification") return `Send notification #${j.payload.notification_id}`;
      return j.kind.replaceAll("_", " ");
    },
    lanesToText: (lanes) => lanes.map((l) => l.join(">")).join(" | "),
    textToLanes: (t) => t.split("|").map((l) => l.split(">").map((c) => c.trim()).filter(Boolean)).filter((l) => l.length),
    notify(msg, kind = "ok") { this.toast = { msg, kind }; clearTimeout(this._t); this._t = setTimeout(() => (this.toast = null), 3500); },
    async guard(fn) { try { await fn(); } catch (e) { this.notify(e.message, "err"); } },

    async refresh(full = false) {
      await this.guard(async () => {
        this.clockInfo = await api("/api/admin/clock");
        const p = await api("/api/admin/students");
        this.students = p.students; this.stageCounts = p.stage_counts;
        this.attention = await api("/api/admin/attention");
        if (this.tab === "outbox") await this.loadOutbox();
        if (this.tab === "simulator") this.metrics = await api("/api/admin/metrics");
        if ((this.tab === "config" || this.tab === "simulator") && (full || !this.cfg)) this.cfg = (await api("/api/admin/config")).config;
        if (this.tab === "tree" && (full && this.treeText === null)) await this.loadTree();
        if (this.detail) await this.openStudent(this.detail.student.id, true);
      });
    },
    async loadOutbox() {
      this.outbox = await api("/api/admin/notifications" + (this.outboxStatus ? `?status=${this.outboxStatus}` : ""));
      this.providerLog = await api("/api/admin/provider-outbox");
    },
    async advance(body) {
      await this.guard(async () => {
        const r = await api("/api/admin/clock/advance", { method: "POST", body });
        this.notify(`Clock now ${this.fmtFull(r.now)} IST · ${r.jobs_run} jobs ran`);
        await this.refresh();
      });
    },
    async openStudent(id, quiet = false) {
      const d = await api(`/api/admin/students/${id}`);
      if (!quiet || !this.detail) {
        this.contact = { parent_phone: d.student.parent_phone, parent_email: d.student.parent_email, student_phone: d.student.student_phone || "" };
        this.resendOpts.request_id = uuid();
      }
      this.detail = d;
    },
    async act(action) {
      await this.guard(async () => {
        await api(`/api/admin/students/${this.detail.student.id}/${action}`, { method: "POST", body: {} });
        this.notify(action === "pause" ? "Automation paused" : "Automation resumed");
        await this.refresh();
      });
    },
    async resend() {
      await this.guard(async () => {
        const r = await api(`/api/admin/students/${this.detail.student.id}/resend`, { method: "POST", body: this.resendOpts });
        this.notify(`Queued ${r.queued} message(s)`);
        this.resendOpts = { ignore_quiet_hours: false, rotate_link: false, request_id: uuid() };
        await this.refresh();
      });
    },
    async addSession() {
      await this.guard(async () => {
        await api(`/api/admin/students/${this.detail.student.id}/sessions`, { method: "POST", body: { in_minutes: 90, title: "Mentor 1:1", kind: "mentor" } });
        this.notify("Session scheduled; reminder 60 min before, missed-check 30 min after");
        await this.refresh();
      });
    },
    async saveContact() {
      await this.guard(async () => {
        await api(`/api/admin/students/${this.detail.student.id}/contact`, { method: "POST", body: this.contact });
        this.notify("Contact updated – use Resend to send again");
        await this.refresh();
      });
    },
    async ackNotif(id) { await api(`/api/admin/attention/notifications/${id}/ack`, { method: "POST" }); this.refresh(); },
    async ackTrigger(id) { await api(`/api/admin/attention/triggers/${id}/ack`, { method: "POST" }); this.refresh(); },
    async saveConfig() {
      await this.guard(async () => {
        await api("/api/admin/config", { method: "PUT", body: this.cfg });
        this.notify("Configuration saved");
      });
    },
    async saveSim() {
      await this.guard(async () => { await api("/api/admin/config", { method: "PUT", body: { simulation: this.cfg.simulation } }); this.notify("Simulation switches saved"); });
    },
    async loadTree() {
      const t = await api("/api/admin/question-tree");
      this.treeText = JSON.stringify(t.tree, null, 2); this.treeVersion = t.version;
      this.resetPreview();
    },
    parseTree() {
      try { this.treeErrors = []; return JSON.parse(this.treeText); } catch (e) { this.treeErrors = ["JSON: " + e.message]; return null; }
    },
    async saveTree() {
      const tree = this.parseTree(); if (!tree) return;
      try {
        const r = await api("/api/admin/question-tree", { method: "PUT", body: { tree, note: this.treeNote } });
        this.treeVersion = r.version; this.notify(`Published tree v${r.version}`);
      } catch (e) { this.treeErrors = e.message.split("; "); }
    },
    async resetPreview() { this.previewAnswers = {}; await this.runPreview(); },
    async runPreview() {
      const tree = this.parseTree(); if (!tree) return;
      try { this.preview = await api("/api/admin/question-tree/preview", { method: "POST", body: { tree, answers: this.previewAnswers } }); }
      catch (e) { this.treeErrors = e.message.split("; "); }
    },
    async previewAnswer(v) {
      this.previewAnswers = { ...this.previewAnswers, [this.preview.question.id]: v };
      this.previewText = ""; this.previewMulti = [];
      await this.runPreview();
    },
    async simulatePayment() {
      await this.guard(async () => {
        const r = await api("/api/admin/sim/payment", { method: "POST", body: this.payForm });
        this.notify(`Payment ${r.payment_id}: ` + r.deliveries.map((d) => d.outcome).join(", "));
        this.payForm = randomStudent();
        await this.refresh();
      });
    },
    async grantTrial() {
      await this.guard(async () => {
        const r = await api("/api/admin/trials", { method: "POST", body: this.trialForm });
        this.notify(`Trial: ${r.outcome} (student #${r.student_id})`);
        this.trialForm = randomStudent();
        await this.refresh();
      });
    },
  },
  mounted() {
    this.refresh(true);
    setInterval(() => this.refresh(), 3000);
  },
});

app.component("student-form", {
  props: ["model"],
  template: `<div>
    <label>Student name<input v-model="model.student_name"></label>
    <label>Student phone (optional)<input v-model="model.student_phone"></label>
    <label>Parent name<input v-model="model.parent_name"></label>
    <label>Parent phone<input v-model="model.parent_phone"></label>
    <label>Parent email<input v-model="model.parent_email"></label>
  </div>`,
});

app.mount("#app");
