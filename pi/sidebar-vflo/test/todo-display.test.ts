import { describe, expect, it } from "vitest";
import { renderSidebar } from "../src/render.js";
import { applyTodoSnapshot, emptyTodoDisplay, todoDisplayFromBranch, visibleTodos } from "../src/todo-display.js";
import { DEFAULT_CONFIG, type TodoItem } from "../src/types.js";

const todo = (id: number, status: TodoItem["status"]): TodoItem => ({ id, subject: `Task ${id}`, status });
const assistant = (stopReason = "stop") => ({ type: "message", message: { role: "assistant", stopReason } });
const result = (tasks: TodoItem[], isError = false) => ({
	type: "message", message: { role: "toolResult", toolName: "todo", details: { tasks }, isError },
});

const theme = { fg: (_color: string, text: string) => text, bold: (text: string) => text };

describe("sidebar todo display", () => {
	it("shows the last two completed tasks, the ongoing one, then the pending ones", () => {
		const state = emptyTodoDisplay();
		applyTodoSnapshot(state, [...Array.from({ length: 8 }, (_, index) => todo(index + 1, "completed")), todo(9, "pending"), todo(10, "in_progress")]);
		const todos = visibleTodos(state);
		const { lines } = renderSidebar(
			{
				model: undefined, thinkingLevel: undefined, context: undefined, diff: undefined,
				limits: { buckets: [] }, usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
				todos, todoProgress: { done: 8, total: 10 }, subagents: [],
			},
			DEFAULT_CONFIG, theme, 44, 80,
		);
		expect(todos.map((item) => item.id)).toEqual([7, 8, 10, 9]);
		const shown = lines.flatMap((line) => line.match(/[☑▶☐] #\d+ Task \d+|\d+\/\d+ done/u) ?? []);
		expect(shown).toEqual(["8/10 done", "☑ #7 Task 7", "☑ #8 Task 8", "▶ #10 Task 10", "☐ #9 Task 9"]);
	});

	it("keeps completed tasks while the list has open ones", () => {
		const state = emptyTodoDisplay();
		applyTodoSnapshot(state, [todo(1, "completed"), todo(2, "in_progress")]);
		state.turns = 20;
		expect(visibleTodos(state).map((item) => item.id)).toEqual([1, 2]);
	});

	it("hides a finished list after five subsequent turns, without deleting the source todos", () => {
		const state = emptyTodoDisplay();
		applyTodoSnapshot(state, [todo(1, "completed"), todo(2, "completed")]);
		state.turns += 1; // The turn that completed #1 does not count as a subsequent turn.
		for (let subsequent = 1; subsequent <= 4; subsequent += 1) {
			state.turns += 1;
			applyTodoSnapshot(state, [todo(1, "completed"), todo(2, "completed")]);
			expect(visibleTodos(state).map((item) => item.id)).toEqual([1, 2]);
		}
		state.turns += 1;
		expect(visibleTodos(state)).toEqual([]);
		expect(state.todos.map((item) => item.id)).toEqual([1, 2]);
	});

	it("resets completion age when a task is reopened or removed", () => {
		const state = emptyTodoDisplay();
		applyTodoSnapshot(state, [todo(1, "completed")]);
		state.turns = 8;
		expect(visibleTodos(state)).toEqual([]);
		applyTodoSnapshot(state, [todo(1, "pending")]);
		applyTodoSnapshot(state, [todo(1, "completed")]);
		expect(visibleTodos(state)).toEqual([todo(1, "completed")]);
		applyTodoSnapshot(state, []);
		state.turns = 16;
		applyTodoSnapshot(state, [todo(1, "completed")]);
		expect(visibleTodos(state)).toEqual([todo(1, "completed")]);
	});

	it("rebuilds from the last valid snapshot with fresh ages, ignoring failed and malformed results", () => {
		// Many turns after the completion: the old age must not hide the task on reload.
		const branch = [
			assistant(), result([todo(1, "completed")]),
			...Array.from({ length: 20 }, () => assistant()),
			result([], true),
			{ type: "message", message: { role: "toolResult", toolName: "todo", details: { tasks: "invalid" } } },
		];
		const state = todoDisplayFromBranch(branch);
		expect(visibleTodos(state)).toEqual([todo(1, "completed")]);
		// The rebuilt completion still ages out through live turns.
		state.turns += 5;
		expect(visibleTodos(state)).toEqual([]);
		expect(todoDisplayFromBranch([...branch, result([])]).todos).toEqual([]);
		// Moving to a different branch must not carry an old branch's state.
		expect(visibleTodos(todoDisplayFromBranch([assistant(), result([todo(2, "pending")])]))).toEqual([todo(2, "pending")]);
	});
});
