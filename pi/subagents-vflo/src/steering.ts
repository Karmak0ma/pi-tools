/**
 * What the parent model says to a subagent while it works (subagent_steer).
 *
 * The child's Pi queues such a message and gives it to the model after the
 * current tool calls. Two things can go wrong around that, and this class
 * exists for them:
 *
 * - The child cannot take a message now: it has not started its run, it shows
 *   a dialog (Herdr refuses to type then), or the user pressed Escape in its
 *   pane, where a message would start a turn the user just stopped. Such a
 *   message is held until the child's events show that it works (again).
 * - The task ends before the model read the message. A message counts as read
 *   only when the child's session has it as a user message. What is left when
 *   the task ends goes into the result, so the parent never assumes that a
 *   correction was followed when it was not.
 */

import type { SubagentProcessControl } from "./tracker.js";

/** Why messages wait in the parent. */
export type SteeringHold = "starting" | "blocked" | "interrupted";

interface SteeringMessage {
  /** Unique first line, by which the message is found in the child's session. */
  heading: string;
  text: string;
  state: "held" | "sending" | "sent";
}

export class SteeringQueue {
  /** Not read yet, oldest first. */
  private messages: SteeringMessage[] = [];
  private count = 0;
  private flushing: Promise<void> | undefined;
  private _hold: SteeringHold | undefined = "starting";

  constructor(private readonly taskId: string) {}

  get hold(): SteeringHold | undefined {
    return this._hold;
  }

  /** Texts that no model call of the child had yet. */
  get unread(): string[] {
    return this.messages.map((message) => message.text);
  }

  add(text: string): void {
    this.messages.push({
      // It also keeps a text that starts with "/" or "!" from being taken for
      // a command by the child's editor.
      heading: `[Message ${++this.count} for ${this.taskId}, from the agent that gave you this task]`,
      text,
      state: "held",
    });
  }

  /** Learn from a child event whether the child can listen, and what it read. */
  observe(event: any): void {
    const message = event.type === "message_end" ? event.message : undefined;
    if (event.type === "subagent_user_message" || message?.role === "user") {
      const text = contentText((message ?? event).content);
      this.messages = this.messages.filter(({ heading }) => !text.includes(heading));
    } else if (event.type === "agent_start") {
      this._hold = undefined;
    } else if (message?.role === "assistant") {
      this._hold = message.stopReason === "aborted" ? "interrupted" : undefined;
    } else if (event.type === "agent_status") {
      if (event.agentStatus === "working") this._hold = undefined;
      else if (event.agentStatus === "blocked") this._hold = "blocked";
    }
  }

  /**
   * Send what is held, in order, if the child can listen. Rejects when a send
   * fails; that message stays held and the next flush tries it again.
   */
  flush(control: SubagentProcessControl | undefined): Promise<void> {
    // One at a time: a send reports events itself, which can call this again.
    this.flushing ??= this.sendHeld(control);
    return this.flushing;
  }

  private async sendHeld(control: SubagentProcessControl | undefined): Promise<void> {
    // Yield first, so that `flushing` is set before a send reports events.
    await Promise.resolve();
    try {
      while (control && !this._hold) {
        const next = this.messages.find((message) => message.state === "held");
        if (!next) return;
        next.state = "sending";
        try {
          const text = `${next.heading}\n\n${next.text}`;
          await (control.steer ? control.steer(text) : control.sendMessage(text, "steer"));
          next.state = "sent";
        } catch (error) {
          next.state = "held";
          throw error;
        }
      }
    } finally {
      // In the same tick as the last look at the messages, so that one added
      // after that look starts a flush of its own.
      this.flushing = undefined;
    }
  }
}

function contentText(content: unknown): string {
  if (typeof content === "string") return content;
  if (!Array.isArray(content)) return "";
  return content.filter((part) => part?.type === "text").map((part) => part.text).join("\n");
}
