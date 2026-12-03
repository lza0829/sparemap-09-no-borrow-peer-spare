import React, { useEffect, useState } from "react";
import { api } from "../api";

export default function Preempt() {
  const [trace, setTrace] = useState(null);
  const [pins, setPins] = useState(null);
  const [cover, setCover] = useState([]);
  const [rules, setRules] = useState(null);
  const [last, setLast] = useState(null);
  const [err, setErr] = useState("");
  const [label, setLabel] = useState(9);

  const load = async () => {
    try {
      const [t, p, c, r] = await Promise.all([
        api(`/抢占/记?label=${label}`),
        api("/抢占/钉"),
        api("/抢占/对拍"),
        api("/块规"),
      ]);
      setTrace(t); setPins(p); setCover(c); setRules(r); setErr("");
    } catch (e) {
      setErr(e.message);
    }
  };
  useEffect(() => { load(); }, [label]);

  const run = async () => {
    setErr(""); setLast(null);
    try {
      const rec = await api("/抢占/记", {
        method: "POST",
        body: JSON.stringify({ label: Number(label) }),
      });
      setLast(rec);
      await load();
    } catch (e) {
      setErr(e.message);
    }
  };

  const listen = async (value) => {
    setErr("");
    try {
      setRules(await api("/块规", { method: "POST", body: JSON.stringify({ last_spare: value }) }));
      await load();
    } catch (e) {
      setErr(e.message);
    }
  };

  const rec = last || (trace && trace.record);

  return (
    <section className="sheet">
      <h2>抢占记9</h2>
      <p className="hint">
        最后一块备块归属：一次只听一种。听磨损预留则磨顶抢9可以占，坏块命中必须失败；
        听坏块优先则物4命中写入可以占，磨顶抢9必须失败。两笔回执与最终映射物理号同屏。
      </p>
      {rules && (
        <div className="form-line">
          <span className="tag">最后一块听 · {rules.last_spare}</span>
          <button className={rules.last_spare === "磨损预留" ? "" : "ghost"} onClick={() => listen("磨损预留")}>
            听磨损预留
          </button>
          <button className={rules.last_spare === "坏块优先" ? "" : "ghost"} onClick={() => listen("坏块优先")}>
            听坏块优先
          </button>
          <select value={label} onChange={(e) => setLabel(Number(e.target.value))}>
            <option value={9}>记9 · 最后一块磨损坏块抢</option>
            <option value={10}>联调一 · 只记磨顶抢9</option>
            <option value={11}>联调二 · 只记坏块命中</option>
            <option value={12}>联调三 · 双备9甲两侧都成功</option>
          </select>
          <button onClick={run}>开抢</button>
        </div>
      )}
      {err && <p className="err">{err}</p>}

      {cover.length > 0 && (
        <div className="card">
          <b>对拍（缺入口先红）</b>
          {cover.map((x) => (
            <p key={x.项} className={x.红 ? "err" : ""}>
              {x.项} · {x.红 ? "红" : "绿"}{x["值"] !== undefined ? ` · ${x["值"]}` : ""}
            </p>
          ))}
        </div>
      )}

      {rec && rec.state && rec.state !== "未开" && (
        <div className="card">
          <b>抢后钉 · 两笔回执与最终映射物理号</b>
          <table>
            <tbody>
              <tr><th>听</th><td>{rec["听"] || (rules && rules.last_spare) || ""}</td></tr>
              <tr><th>写前空闲</th><td>{rec.pre_free}</td></tr>
              <tr><th>写后空闲</th><td>{rec.spare_after}</td></tr>
              <tr><th>磨顶抢9</th><td>{rec.wear_result} · {rec.wear_receipt || "—"}</td></tr>
              <tr><th>坏块命中</th><td>{rec.bad_result} · {rec.bad_receipt || "—"}</td></tr>
              <tr><th>胜出物理号</th><td>{rec.winner_phys ?? "无"}</td></tr>
              <tr><th>逻2 映射</th><td>{rec.wear_landed_phys ?? "—"}</td></tr>
              <tr><th>逻4 映射</th><td>{rec.bad_landed_phys ?? "—"}</td></tr>
              <tr><th>判定</th><td>{rec.state}{rec.ok ? " · 账平" : " · 账不平"}</td></tr>
            </tbody>
          </table>
          {rec.disputes && rec.disputes.length > 0 && (
            <p className="err">{rec.disputes.join("；")}</p>
          )}
        </div>
      )}

      {trace && trace.prints && (
        <div className="card">
          <b>两拓印（先成立再开抢）</b>
          <p>{trace.prints["磨损阈值旁读拓印"]}</p>
          <p>{trace.prints["物4已坏文案拓印"]}</p>
          <p className={trace.prints["可用入口"].includes("缺") ? "err" : ""}>{trace.prints["可用入口"]}</p>
          <p>当前卡名 · {trace["当前卡名"]} · 写前空闲 · {trace["写前空闲"]}</p>
        </div>
      )}

      {pins && pins.pins && pins.pins.length > 0 && (
        <div className="card">
          <b>已钉的抢占（进程重开后仍可读）</b>
          <table>
            <thead>
              <tr><th>格</th><th>听</th><th>写前</th><th>写后</th><th>磨顶</th><th>坏块</th><th>胜出</th><th>账</th></tr>
            </thead>
            <tbody>
              {pins.pins.map((p) => (
                <tr key={p.label}>
                  <td>{p.label}</td><td>{p["听"]}</td><td>{p.pre_free}</td><td>{p.spare_after}</td>
                  <td>{p.wear_result}</td><td>{p.bad_result}</td><td>{p.winner_phys ?? "无"}</td>
                  <td className={p.ok ? "" : "err"}>{p.ok ? "平" : p.disputes.join("；")}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
