export type NodeType = "Component" | "Developer" | "File" | "PR" | "Issue";
export interface GraphNode { id: string; type: NodeType; label: string; properties: Record<string, unknown> }
export interface GraphEdge {id: string; source: string; target: string; type: string; properties: Record<string, unknown>}
export interface GraphData {nodes: GraphNode[]; edges: GraphEdge[]; truncated?: boolean; total_nodes?: number; rows?: Record<string, unknown>[]}
export interface Contributor {name?: string; email?: string; username?: string; contribution: number}
export interface Score {bus_factor: number; contribution_loss: number; contributors?: number; developers: Contributor[]; source?: string}
export interface ComponentScore extends Score {id: string; name: string; files?: number; all_developers?: ImpactContributor[]}
export interface ContributionWeights {commit_weight: number; pr_weight_open: number; pr_weight_close: number; review_weight: number; comment_weight: number; issue_weight: number}
export const defaultWeights: ContributionWeights = {commit_weight: 5, pr_weight_open: 4, pr_weight_close: 4, review_weight: 3, comment_weight: 2, issue_weight: 1};
export const weightControls: {key: keyof ContributionWeights; label: string}[] = [
  {key: "commit_weight", label: "Commits"}, {key: "pr_weight_open", label: "PRs opened"},
  {key: "pr_weight_close", label: "PRs closed"}, {key: "review_weight", label: "PR reviews"},
  {key: "comment_weight", label: "PR comments"},
  {key: "issue_weight", label: "Issue comments"},
];
export interface AnalysisData {reviews_available: boolean; weights: ContributionWeights; repo: string; p: number; project: Score | null; components: ComponentScore[]; notes: string[]}
export const colors: Record<NodeType, string> = {Component: "#d7ad64", Developer: "#b49be9", File: "#6db6ae", PR: "#e48e9c", Issue: "#7d9ed6"};
export const nodeTypes = Object.keys(colors) as NodeType[];
export async function request<T>(path: string, options?: RequestInit): Promise<T> {
  const response = await fetch(`/api/${path}`, options);
  if (!response.ok) {let message = "The local API is unavailable. Start the Python API and retry."; try {message = (await response.json()).error || message;} catch { /* Non-JSON proxy errors. */ } throw new Error(message);}
  return response.json();
}
export interface ImpactContributor extends Contributor {developer_id: string; weighted_score: number; removed?: boolean}
export interface FileImpact {id: string; name: string; status: "uncovered" | "reduced" | "retained" | "unmapped"; before_authors: number; after_authors: number; before_commits: number; after_commits: number}
export interface ComponentImpactData {
  component: {id: string; name: string}; repo: string; p: number; weights: ContributionWeights; reviews_available: boolean;
  removed_ids: string[]; removed_developers: ImpactContributor[]; contributors: ImpactContributor[];
  contribution_loss: number; before: {weighted_score: number; contributors: number; covered_files: number};
  after: {weighted_score: number; contributors: number; covered_files: number};
  file_count: number; newly_uncovered: number; reduced_files: number; unmapped_files: number;
  files: FileImpact[]; graph: GraphData;
}

export type RecommendationStrategy = "readiness" | "contribution" | "coverage" | "combined";
export interface TransferCandidate {
  developer_id: string; name?: string; email?: string; github_id?: number;
  current_contribution: number; contribution_gain: number;
  known_components: number; known_components_after: number;
  coverage_growth: number; similarity: number | null; score: number;
  weighted_activity?: number;
}
export interface RecommendationData {
  component: { id: string; name: string }; strategy: RecommendationStrategy;
  candidates: TransferCandidate[]; eligible_count: number;
  semantic_available: boolean; semantic_reason: string | null; notes: string[];
}
