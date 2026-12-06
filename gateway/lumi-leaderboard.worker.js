// Lumi AI — bảng xếp hạng thời gian học, chạy bằng Puter Workers (không cần máy chủ riêng).
// Cách đưa lên mạng (chọn một):
//  1) Đăng nhập puter.com -> tải file này lên -> bấm chuột phải vào file -> "Publish as Worker" -> đặt tên (ví dụ lumi-lb).
//  2) Hoặc dùng Puter CLI:  npm install -g @heyputer/cli   rồi   puter worker deploy lumi-leaderboard.worker.js lumi-lb
// Xong bạn có địa chỉ dạng https://lumi-lb.puter.work — dán vào LEADERBOARD_URL trong index.html.
// Dữ liệu nằm trong kho dữ liệu của TÀI KHOẢN PUTER CỦA BẠN (me.puter). Chỉ người dùng tự bật tham gia mới hiện trên bảng.

const PFX = 'lumi-lb:u:';
const vnNow = () => new Date(Date.now() + 7 * 3600 * 1000);   // đọc bằng getUTC* để ra giờ Việt Nam
const iso = d => d.toISOString().slice(0, 10);
const json = (o, status = 200) => new Response(JSON.stringify(o), { status, headers: { 'Content-Type': 'application/json' } });
const prune = rec => { const ks = Object.keys(rec.days || {}).sort(); ks.slice(0, Math.max(0, ks.length - 62)).forEach(k => delete rec.days[k]); };

// Báo số giây học hôm nay (chống gian lận cơ bản: số giây không tăng nhanh hơn thời gian thật trôi qua)
router.put('/v1/study', async ({ request, user }) => {
    if (!user) return json({ detail: 'Cần đăng nhập Puter' }, 401);
    const { uuid } = await user.puter.getUser();
    const body = await request.json().catch(() => ({}));
    const sec = Math.floor(Number(body.sec));
    if (!Number.isFinite(sec) || sec < 0) return json({ detail: 'Giá trị không hợp lệ' }, 400);
    const d = vnNow(), today = iso(d), now = Date.now();
    const sinceMidnight = d.getUTCHours() * 3600 + d.getUTCMinutes() * 60 + d.getUTCSeconds();
    const rec = (await me.puter.kv.get(PFX + uuid)) || { nick: '', optin: false, days: {}, total: 0 };
    const old = rec.days[today] || 0, last = rec.last && rec.last.day === today ? rec.last.at : null;
    const cap = last === null ? sinceMidnight : Math.min(sinceMidnight, old + Math.floor((now - last) / 1000) + 90);
    const next = Math.max(old, Math.min(sec, cap));
    rec.days[today] = next; rec.total = (rec.total || 0) + (next - old); rec.last = { day: today, at: now };
    prune(rec);
    await me.puter.kv.set(PFX + uuid, rec);
    return json({ sec: next });
});

// Đặt biệt danh và bật/tắt tham gia xếp hạng
router.post('/v1/profile', async ({ request, user }) => {
    if (!user) return json({ detail: 'Cần đăng nhập Puter' }, 401);
    const { uuid } = await user.puter.getUser();
    const b = await request.json().catch(() => ({}));
    const nick = String(b.nick || '').replace(/[\u0000-\u001f<>]/g, '').trim().slice(0, 20), optin = !!b.optin;
    if (optin && nick.length < 2) return json({ detail: 'Biệt danh cần ít nhất 2 ký tự' }, 400);
    const rec = (await me.puter.kv.get(PFX + uuid)) || { days: {}, total: 0 };
    rec.nick = nick; rec.optin = optin;
    await me.puter.kv.set(PFX + uuid, rec);
    return json({ ok: true });
});

// Xóa dữ liệu xếp hạng của chính người gọi
router.delete('/v1/profile', async ({ user }) => {
    if (!user) return json({ detail: 'Cần đăng nhập Puter' }, 401);
    const { uuid } = await user.puter.getUser();
    await me.puter.kv.del(PFX + uuid);
    return json({ ok: true });
});

// Bảng xếp hạng: period = day | week | month | all
router.get('/v1/leaderboard', async ({ request, user }) => {
    const period = new URL(request.url).searchParams.get('period') || 'week';
    const d = vnNow(), today = iso(d), wd = (d.getUTCDay() + 6) % 7;
    const starts = { day: today, week: iso(new Date(d.getTime() - wd * 86400000)), month: today.slice(0, 8) + '01', all: null };
    if (!(period in starts)) return json({ detail: 'period không hợp lệ' }, 400);
    const start = starts[period];
    const sumOf = rec => start === null ? (rec.total || 0) : Object.entries(rec.days || {}).reduce((a, [k, v]) => (k >= start ? a + v : a), 0);
    const myUuid = user ? (await user.puter.getUser()).uuid : null;
    const rows = (await me.puter.kv.list(PFX, true)) || [];
    const all = rows.filter(r => r && r.value).map(r => ({ uuid: String(r.key).slice(PFX.length), rec: r.value, sec: sumOf(r.value) }));
    const board = all.filter(x => x.rec.optin && x.sec > 0).sort((a, b) => b.sec - a.sec);
    const mine = all.find(x => x.uuid === myUuid);
    const rank = mine && mine.rec.optin ? board.filter(x => x.sec > mine.sec).length + 1 : null;
    return json({
        top: board.slice(0, 20).map(x => ({ nick: x.rec.nick, sec: x.sec, me: x.uuid === myUuid })),
        me: { sec: mine ? mine.sec : 0, rank },
        profile: { nick: mine ? mine.rec.nick || '' : '', optin: !!(mine && mine.rec.optin) }
    });
});
