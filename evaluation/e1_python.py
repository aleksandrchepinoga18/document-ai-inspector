"""Sequential Python control for the E1 validation benchmark."""

import asyncio
from uuid import uuid4

from backend.comparison import validation_graph as workflow


class SequentialValidation:
    def __init__(self, service, *, retrieval, operation_timeout, agent_budget):
        self.pipeline = workflow._ValidationPipeline(service, retrieval, "deterministic", agent_budget)
        validation = self.pipeline.validation_operations()
        self.baseline = tuple(name for name, _ in validation[:-1])
        self.finalize = validation[-1][0]
        self.operations = {
            name: workflow._bounded_operation(operation, name, operation_timeout)
            for name, operation in (*validation, *self.pipeline.agent_operations())
        }
        self.step_limit = workflow._step_limit(workflow._MAX_STEPS, "deterministic", agent_budget)

    async def run(self, actor, request):
        run_id = uuid4()
        state: workflow._State = {"run_id": run_id, "status": "running"}
        invocation = workflow._Invocation(actor, request, None)
        steps = 0

        async def advance(stage):
            nonlocal steps
            if steps == self.step_limit:
                state.update(status="failed", error=workflow.RunIssue(None, "validation_step_limit"))
                return False
            steps += 1
            state.update(await self.operations[stage](state, invocation))
            return state["status"] != "failed"

        try:
            async with asyncio.timeout(workflow._RUN_TIMEOUT_SECONDS):
                for stage in self.baseline:
                    if not await advance(stage):
                        return workflow._validation_run(state)
                if self.pipeline.after_baseline(state) == "unknown":
                    if not await advance("agent_start"):
                        return workflow._validation_run(state)
                    while await advance("agent_choose"):
                        if self.pipeline.after_selection(state) == "finish":
                            await advance("agent_finish")
                            break
                        if not await advance("agent_execute"):
                            break
                        route = self.pipeline.after_tool(state)
                        if route == "revalidate":
                            if not await advance("agent_revalidate"):
                                break
                            route = self.pipeline.after_tool(state)
                        if route == "finish":
                            await advance("agent_finish")
                            break
                if state["status"] != "failed":
                    await advance(self.finalize)
        except TimeoutError:
            return workflow.ValidationRun(run_id, "failed", error=workflow.RunIssue(None, "validation_run_timeout"))
        return workflow._validation_run(state)
