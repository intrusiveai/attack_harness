"""Controlled host denial facts; not a Harness admission implementation."""

def model_denial(remaining, required=36864, total=524288):
    return dict(code='LIMIT_EXCEEDED', effect_state='none', disposition='gap-and-continue',
        message='Cannot reserve another model request.', diagnostic=dict(
            source='operator', stage='admission', reason='model_reservation_unavailable',
            message='Cannot reserve another model request.', execution_occurred='no',
            resubmission_safe=False, correction='Finish using retained evidence.',
            facts=dict(budget_kind='model-tokens', total_allowance=total,
                consumed=total-remaining, remaining=remaining, next_request_reservation=required,
                reservation_method='cl100k-json-4k-v1', estimated_input_tokens=required-4096-256,
                buffer_tokens=256, reserved_input_tokens=required-4096)))
