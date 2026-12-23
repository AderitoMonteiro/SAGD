from copy import deepcopy
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP


PERSONAL_COMPETENCIES = [
    'Competência pessoal e relacional 1',
    'Competência pessoal e relacional 2',
    'Competência pessoal e relacional 3',
]

STRATEGIC_COMPETENCIES = [
    'Planeia e executa as tarefas de forma metódica, eficaz e eficiente para concretizar os objetivos do serviço.',
    'Atua de modo independente e proativo, tomando iniciativas e resolvendo problemas.',
    'Representa o serviço ou a organização em grupos de trabalho, reuniões e eventos.',
]

OBJECTIVE_ROWS = [
    ('Organizacional', Decimal('0.05')),
    ('Departamental / Unidade', Decimal('0.20')),
    ('Objetivo individual 1', Decimal('0.25')),
    ('Objetivo individual 2', Decimal('0.25')),
    ('Objetivo individual 3', Decimal('0.25')),
]

OBJECTIVE_DIMENSION_WEIGHT = Decimal('0.50')
COMPETENCY_DIMENSION_WEIGHT = Decimal('0.50')
DOWNWARD_EVALUATION_WEIGHT = Decimal('0.90')
SELF_ASSESSMENT_WEIGHT = Decimal('0.10')
PERFORMANCE_BANDS = [
    {'code': 'E', 'label': 'Resultados inferiores ao esperado', 'range': '0,00 a 2,00', 'maximum': Decimal('2.00')},
    {'code': 'D', 'label': 'Necessita Melhorar', 'range': '2,01 a 3,00', 'maximum': Decimal('3.00')},
    {'code': 'C', 'label': 'Bom', 'range': '3,01 a 4,00', 'maximum': Decimal('4.00')},
    {'code': 'B', 'label': 'Muito Bom', 'range': '4,01 a 4,50', 'maximum': Decimal('4.50')},
    {'code': 'A', 'label': 'Excepcional', 'range': '4,51 a 5,00', 'maximum': Decimal('5.00')},
]


def qualitative_result(score):
    """Map a quantitative final score to the qualitative scale in the evaluation sheet."""
    if score in (None, ''):
        return None
    try:
        value = Decimal(str(score)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        return None
    if value < Decimal('0.00') or value > Decimal('5.00'):
        return None
    for band in PERFORMANCE_BANDS:
        if value <= band['maximum']:
            return {key: value for key, value in band.items() if key != 'maximum'}
    return None


def initial_final_data(*, employee, evaluator, cycle, department_name=''):
    """Create the evaluation snapshot with the current final-score distribution."""
    return {
        'schema_version': 2,
        'identification': {
            'evaluator_name': (evaluator.get_full_name() or evaluator.get_username()) if evaluator else 'Por definir',
            'evaluator_position': '',
            'evaluator_number': '',
            'employee_name': employee.get_full_name() or employee.get_username(),
            'employee_position': '',
            'employee_number': '',
            'department': department_name,
            'period_start': cycle.start_date.isoformat(),
            'period_end': cycle.end_date.isoformat(),
        },
        'personal_competencies': [
            {'label': label, 'weight': '0.15', 'score': ''}
            for label in PERSONAL_COMPETENCIES
        ],
        'strategic_competencies': [
            {'label': label, 'weight': '0.15', 'score': ''}
            for label in STRATEGIC_COMPETENCIES
        ],
        'self_assessment': {'justification': '', 'submitted_at': ''},
        'objectives': [
            {'label': label, 'weight': str(weight), 'expectation': '', 'score': ''}
            for label, weight in OBJECTIVE_ROWS
        ],
        'not_evaluated': {'checked': False, 'reason': ''},
        'training': {'areas': '', 'actions': ''},
        'communication': {'meeting_date': '', 'observations': '', 'employee_ack_date': ''},
        'homologation': {'date': '', 'decision': 'pending', 'note': '', 'signed_by': ''},
        'appeal': {'filed': '', 'decision': '', 'date': ''},
        'hierarchical_appeal': {'filed': '', 'decision': '', 'date': ''},
        'overall_feedback': '',
        'score_summary': {},
    }


def final_data_for(evaluation):
    """Return a complete form payload and preserve unfinished records from the old layout."""
    saved = evaluation.final_data if isinstance(evaluation.final_data, dict) else {}
    try:
        current_department = evaluation.employee.department_profile.department
        department_name = current_department.name if current_department else ''
    except Exception:
        department_name = ''
    defaults = initial_final_data(
        employee=evaluation.employee,
        evaluator=evaluation.evaluator or evaluation.employee,
        cycle=evaluation.cycle,
        department_name=department_name,
    )

    if saved and not saved.get('schema_version') and evaluation.status in {'pending', 'draft'}:
        # Preserve the original payload for audit while unfinished forms move to the new weights.
        result = deepcopy(defaults)
        for section in ('identification', 'self_assessment', 'not_evaluated', 'training',
                        'communication', 'homologation', 'appeal', 'hierarchical_appeal'):
            result[section] = {**defaults[section], **(saved.get(section) or {})}
        result['overall_feedback'] = saved.get('overall_feedback', '')
        old_objectives = saved.get('objectives') or []
        for index, row in enumerate(result['objectives']):
            if index < len(old_objectives) and isinstance(old_objectives[index], dict):
                old_row = old_objectives[index]
                row['score'] = old_row.get('score', '')
                row['expectation'] = old_row.get('expectation', '')
                if index >= 2:
                    row['label'] = old_row.get('label') or row['label']
        result['legacy_assessment_v1'] = {
            'personal_competencies': deepcopy(saved.get('personal_competencies') or []),
            'strategic_competencies': deepcopy(saved.get('strategic_competencies') or []),
            'objectives': deepcopy(old_objectives),
            'score_summary': deepcopy(saved.get('score_summary') or {}),
            'manager_score': str(evaluation.manager_score) if evaluation.manager_score is not None else '',
        }
        result['objectives'] = apply_objective_weights(result['objectives'])
        return result

    result = deepcopy(saved) if saved else deepcopy(defaults)
    for key, value in defaults.items():
        if key not in result:
            result[key] = value
    for section in ('identification', 'self_assessment', 'not_evaluated', 'training',
                    'communication', 'homologation', 'appeal', 'hierarchical_appeal'):
        result[section] = {**defaults[section], **(result.get(section) or {})}
    for section in ('personal_competencies', 'strategic_competencies', 'objectives'):
        saved_rows = result.get(section) or []
        default_rows = defaults[section]
        result[section] = [
            {**default_rows[index], **saved_rows[index]}
            if index < len(saved_rows) and isinstance(saved_rows[index], dict)
            else default_rows[index]
            for index in range(max(len(default_rows), len(saved_rows)))
        ]
    result['objectives'] = apply_objective_weights(result['objectives'])
    return result


def apply_objective_weights(rows):
    """Apply objective weights and split the individual share over two or three goals."""
    rows = deepcopy(rows)
    if len(rows) < 5:
        return rows
    rows[0]['weight'] = '0.05'
    rows[1]['weight'] = '0.20'
    individual_rows = rows[2:5]
    scored = [row for row in individual_rows if row.get('score') not in (None, '')]
    if len(scored) in (2, 3):
        share = Decimal('0.75') / Decimal(len(scored))
        for row in individual_rows:
            row['weight'] = str(share) if row in scored else '0'
    else:
        for row in individual_rows:
            row['weight'] = '0.25'
    return rows


def calculate_final_score(evaluation, data):
    """Calculate the final 1–5 score using objectives (50%) and competencies (50%)."""
    try:
        personal = [Decimal(str(row['score'])) for row in data['personal_competencies']]
        strategic = [Decimal(str(row['score'])) for row in data['strategic_competencies']]
        objective_rows = data['objectives']
        organizational = Decimal(str(objective_rows[0]['score']))
        departmental = Decimal(str(objective_rows[1]['score']))
        individual_scores = [
            Decimal(str(row['score'])) for row in objective_rows[2:5]
            if row.get('score') not in (None, '')
        ]
    except (InvalidOperation, TypeError, KeyError, ValueError, IndexError):
        return None, {}
    if len(personal) != 3 or len(strategic) != 3 or len(individual_scores) not in (2, 3):
        return None, {}
    all_scores = personal + strategic + [organizational, departmental] + individual_scores
    if any(not Decimal('1') <= score <= Decimal('5') for score in all_scores):
        return None, {}
    if evaluation.self_score is None:
        return None, {}
    self_score = Decimal(evaluation.self_score)
    if not Decimal('1') <= self_score <= Decimal('5'):
        return None, {}

    personal_score = sum(personal, Decimal('0')) / Decimal('3')
    strategic_score = sum(strategic, Decimal('0')) / Decimal('3')
    descending_score = sum(personal + strategic, Decimal('0')) / Decimal('6')
    individual_score = sum(individual_scores, Decimal('0')) / Decimal(len(individual_scores))
    objective_score = (
        organizational * Decimal('0.05')
        + departmental * Decimal('0.20')
        + individual_score * Decimal('0.75')
    )
    competency_score = (
        descending_score * DOWNWARD_EVALUATION_WEIGHT
        + self_score * SELF_ASSESSMENT_WEIGHT
    )
    overall = (
        objective_score * OBJECTIVE_DIMENSION_WEIGHT
        + competency_score * COMPETENCY_DIMENSION_WEIGHT
    ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    components = {
        'organizational': organizational,
        'departmental': departmental,
        'individual': individual_score,
        'objectives': objective_score,
        'personal': personal_score,
        'strategic': strategic_score,
        'descending': descending_score,
        'self': self_score,
        'competencies': competency_score,
    }
    summary = {
        key: str(value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))
        for key, value in components.items()
    }
    summary.update({
        'rao': summary['objectives'],
        'poq': '50%',
        'rac': summary['competencies'],
        'pcc': '50%',
    })
    classification = qualitative_result(overall)
    if classification:
        summary['qualitative'] = classification['code']
        summary['qualitative_label'] = classification['label']
        summary['qualitative_range'] = classification['range']
    return overall, summary
