import { useEffect, useId, useState } from "react";
import { Info, RotateCcw } from "lucide-react";
import { request, type ContributionWeights, type RecommendationData, type RecommendationStrategy } from "./types";
import { demoRecommendations } from "./demo";

interface Props { repo: string; componentId: string; sample: boolean; weights: ContributionWeights; busFactor: number }
const percent = (n: number) => `${(n * 100).toFixed(1)}%`;

export default function KnowledgeTransfer({ repo, componentId, sample, weights, busFactor }: Props) {
  const id = useId();
  const [strategy, setStrategy] = useState<RecommendationStrategy>("readiness");
  const [threshold, setThreshold] = useState(10), [k, setK] = useState("5");
  const [similarityWeight, setSimilarityWeight] = useState(1), [coverageWeight, setCoverageWeight] = useState(1);
  const [data, setData] = useState<RecommendationData | null>(null), [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const invalid = !/^\d+$/.test(k) || +k < 1 || +k > 100 ? "Top k must be an integer between 1 and 100." :
    strategy === "combined" && similarityWeight + coverageWeight === 0 ? "Set at least one recommendation weight above zero." : "";

  useEffect(() => {
    const controller = new AbortController();
    let cancelled = false;
    setData(null); setError(""); setLoading(!invalid);
    if (invalid) return () => controller.abort();
    const timer = setTimeout(async () => {
      try {
        const query = new URLSearchParams({ repo, component_id: componentId, strategy, k,
          knowledge_threshold: String(threshold / 100), similarity_weight: String(similarityWeight),
          coverage_weight: String(coverageWeight),
          ...Object.fromEntries(Object.entries(weights).map(([key, value]) => [key, String(value)])) });
        const result = sample ? demoRecommendations(componentId, strategy, +k, threshold / 100, weights, similarityWeight, coverageWeight) :
          await request<RecommendationData>(`component-recommendations?${query}`, { signal: controller.signal });
        if (!cancelled) setData(result);
      } catch (e) {
        if (!cancelled) setError((e as Error).message);
      } finally { if (!cancelled) setLoading(false); }
    }, 250);
    return () => { cancelled = true; clearTimeout(timer); controller.abort(); };
  }, [repo, componentId, sample, strategy, k, threshold, weights, similarityWeight, coverageWeight, invalid]);

  return <section className="knowledge-transfer" aria-labelledby={`${id}-heading`} aria-busy={loading}>
    <header className="transfer-heading"><div><h3 id={`${id}-heading`}>Knowledge transfer recommendations</h3>
      <p>Find developers who could gain knowledge of this component.</p></div>
      {busFactor > 0 && busFactor <= 2 && <span className="transfer-priority">Priority · BF {busFactor}</span>}
    </header>
    <div className="transfer-controls">
      <label htmlFor={`${id}-strategy`}>Ranking strategy<select id={`${id}-strategy`} value={strategy} onChange={e => setStrategy(e.target.value as RecommendationStrategy)}>
        <option value="readiness">Recipient readiness</option>
        <option value="contribution">Largest contribution gain</option><option value="coverage">Largest relative coverage growth</option>
        <option value="combined" disabled={data?.semantic_available === false}>Similarity + coverage growth</option>
      </select></label>
      <label htmlFor={`${id}-k`}>Top k developers<input id={`${id}-k`} type="number" min={1} max={100} step={1} value={k} onChange={e => setK(e.target.value)} /></label>
      <label className="weight-slider" htmlFor={`${id}-threshold`}><span>Knowledge threshold<output>{threshold}%</output></span>
        <input id={`${id}-threshold`} type="range" min={1} max={100} step={1} value={threshold} onChange={e => setThreshold(+e.target.value)} aria-valuetext={`${threshold} percent contribution share`} />
      </label>
    </div>
    <p className="transfer-explanation">A known component requires at least {threshold}% of its weighted contributions. Recipients must know another component and be below this threshold here.</p>
    {strategy === "combined" && <div className="transfer-blend">
      <div className="transfer-blend-heading"><p>Balance related experience with growth in knowledge coverage.</p><button className="button secondary" onClick={() => { setSimilarityWeight(1); setCoverageWeight(1); }}><RotateCcw size={13} />Equal weights</button></div>
      <div className="transfer-weight-sliders">{[{ key: "similarity", label: "Semantic similarity", value: similarityWeight, set: setSimilarityWeight }, { key: "coverage", label: "Coverage growth", value: coverageWeight, set: setCoverageWeight }].map(control =>
        <label className="weight-slider" htmlFor={`${id}-${control.key}`} key={control.key}><span>{control.label}<output>×{control.value}</output></span>
          <input id={`${id}-${control.key}`} type="range" min={0} max={20} step={.5} value={control.value} onChange={e => control.set(+e.target.value)} /></label>)}</div>
    </div>}
    {(invalid || error) && <p className="transfer-error" role="alert">{invalid || error}</p>}
    {loading && <p role="status" className="transfer-status">Ranking eligible developers…</p>}
    {data && <>
      {data.notes.map(note => <p className="transfer-note" key={note}><Info size={14} />{note}</p>)}
      {!data.semantic_available && <p className="transfer-note"><Info size={14} />{data.semantic_reason}</p>}
      {!(strategy === "combined" && !data.semantic_available) && <>
        <p className="transfer-count" role="status">Showing {data.candidates.length} of {data.eligible_count} eligible developers · {sample ? "Illustrative sample" : "Hypothetical transfers"}</p>
        {data.candidates.length ? <div className="transfer-table-scroll"><table className="transfer-table"><thead><tr><th scope="col">Rank / developer</th><th scope="col">Current share</th><th scope="col">Gain to threshold</th><th scope="col">Known components</th><th scope="col">Coverage growth</th>{strategy === "readiness" && <th scope="col">Weighted activity</th>}{strategy === "combined" && <th scope="col">Similarity</th>}<th scope="col">Ranking score</th></tr></thead><tbody>
          {data.candidates.map((c, i) => <tr key={c.developer_id}><th scope="row"><span className="transfer-rank">{i + 1}</span>{c.name || c.email || c.developer_id}{c.email && c.name && <small>{c.email}</small>}</th>
            <td>{percent(c.current_contribution)}</td><td title="Percentage points">+{(c.contribution_gain * 100).toFixed(1)} pp</td><td>{c.known_components} → {c.known_components_after}</td>
            <td>+{percent(c.coverage_growth)}</td>{strategy === "readiness" && <td>{c.weighted_activity?.toLocaleString(undefined, { maximumFractionDigits: 1 }) ?? "—"}</td>}{strategy === "combined" && <td>{c.similarity == null ? "—" : c.similarity.toFixed(3)}</td>}
            <td className="transfer-score">{strategy === "contribution" ? `+${(c.score * 100).toFixed(1)} pp` : strategy === "coverage" ? `+${percent(c.score)}` : c.score.toFixed(3)}</td></tr>)}
        </tbody></table></div> : <p className="transfer-status">No eligible developers at this threshold. Adjust the knowledge threshold or activity weights.</p>}
      </>}
    </>}
    <p className="transfer-method">{strategy === "readiness" ? "Ranks eligible developers by weighted activity summed across this repository’s components." : strategy === "contribution" ? "Ranked by the gap between current contribution and the knowledge threshold; lower starting shares gain more." : strategy === "coverage" ? "Ranked by one new component divided by the number already known; narrower existing knowledge gives greater relative growth." : "Similarity averages known components using the developer’s weighted activity, then blends with relative coverage growth using your weights."} Each result models one independent transfer.</p>
  </section>;
}
