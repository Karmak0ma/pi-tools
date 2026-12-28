import { normalizeTodoDetails } from "./state.js";
import type { TodoItem } from "./types.js";

// Age only the sidebar's copy of a finished list. The todo tool still owns
// the full task list, including tasks that this panel no longer shows.
export const COMPLETED_TODO_TURNS = 5;
export const COMPLETED_TODOS_SHOWN = 2;

export interface TodoDisplayState {
	turns: number;
	todos: TodoItem[];
	completedAt: Map<number, number>;
}

export function emptyTodoDisplay(): TodoDisplayState {
	return { turns: 0, todos: [], completedAt: new Map() };
}

export function applyTodoSnapshot(state: TodoDisplayState, todos: TodoItem[], completionTurn = state.turns + 1): void {
	const previous = state.completedAt;
	const completedAt = new Map<number, number>();
	for (const todo of todos) {
		if (todo.status === "completed") {
			// Repeated 'list' results must not make an old completion young again.
			// A task that was reopened (or removed) has no age to retain.
			completedAt.set(todo.id, previous.get(todo.id) ?? completionTurn);
		}
	}
	state.todos = todos;
	state.completedAt = completedAt;
}

// The last completed tasks, the ongoing ones, then what is to come. Completed
// tasks stay while the list has open ones; a finished list ages out.
export function visibleTodos(state: TodoDisplayState): TodoItem[] {
	const having = (status: TodoItem["status"]): TodoItem[] => state.todos.filter((todo) => todo.status === status);
	const active = [...having("in_progress"), ...having("pending")];
	const completed = having("completed").filter((todo) =>
		active.length > 0 || state.turns - (state.completedAt.get(todo.id) ?? state.turns) < COMPLETED_TODO_TURNS);
	return [...completed.slice(-COMPLETED_TODOS_SHOWN), ...active];
}

function branchMessage(entry: unknown): Record<string, unknown> | undefined {
	if (typeof entry !== "object" || entry === null || !("type" in entry) || entry.type !== "message" ||
		!("message" in entry)) return undefined;
	const message = entry.message;
	return typeof message === "object" && message !== null ? message as Record<string, unknown> : undefined;
}

// Rebuild the panel from the saved branch (session start, /reload, tree navigation).
//
// Only the LAST valid todo snapshot matters. Completion ages are deliberately
// NOT replayed from the old turn history: a user who reloads or resumes a
// session sees the full list in rpiv-todo's own widget for a moment, and
// expects the same list in the sidebar. Replaying ages would hide every task
// that finished more than five turns ago, so a fully completed list would
// show an empty panel. Every completed task therefore gets a fresh five-turn
// window from the moment of the rebuild. Live ageing (turn_end) is unchanged.
export function todoDisplayFromBranch(branch: readonly unknown[]): TodoDisplayState {
	const state = emptyTodoDisplay();
	for (const entry of branch) {
		const message = branchMessage(entry);
		if (message?.role !== "toolResult" || message.toolName !== "todo" || message.isError === true) continue;
		const todos = normalizeTodoDetails(message.details);
		if (todos !== undefined) applyTodoSnapshot(state, todos, state.turns);
	}
	return state;
}
