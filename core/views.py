import calendar
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth import get_user_model
from django.db.models import Count, Exists, F, OuterRef, Subquery, Sum
from django.core.paginator import Paginator
from django.utils import timezone
from django.urls import reverse
from django.shortcuts import get_object_or_404, redirect, render
from django.http import Http404, HttpResponseForbidden, JsonResponse
from django.views.decorators.http import require_GET, require_POST

from .models import (AprovacaoTarefa, Cycle, Department, DepartmentObjective, Domain, Evaluation, FollowUp, IndividualObjective,
                    InstitutionalObjective, Objective, RegistoOcorrencia, SystemNotificationRead, UserDepartment, Validation, get_domain)
from .evaluation_final import (
    PERFORMANCE_BANDS,
    apply_objective_weights,
    calculate_final_score,
    final_data_for,
    initial_final_data,
    qualitative_result,
)


PHASES = [
    ('01', 'Planejamento', 'Até 15 jan', 'Definição dos objetivos organizacionais e individuais'),
    ('02', 'Acompanhamento contínuo', 'Durante todo o ciclo', 'Registros, feedbacks e ajustes de rota'),
    ('03', 'Avaliação intercalar', 'Até 15 jul', 'Autoavaliação e reunião de alinhamento'),
    ('04', 'Avaliação final', 'Até 1ª semana jan', 'Consolidação dos resultados e competências'),
    ('05', 'Feedback e validação', 'Janeiro', 'Validação da chefia, RH e Conselho'),
    ('06', 'Encerramento', 'Até 15 jan', 'Arquivo do resultado e novo ciclo'),
]


def paginate_records(request, records, parameter='page', *, per_page=10):
    return Paginator(records, per_page).get_page(request.GET.get(parameter))


def planning_objective_summary(outcomes, weight):
    total = len(outcomes)
    completed = sum(is_completed for is_completed, _ in outcomes)
    applied_weight = sum(percentage for _, percentage in outcomes)
    completed_weight = sum(percentage for is_completed, percentage in outcomes if is_completed)
    execution = Decimal(completed_weight) / applied_weight if applied_weight else Decimal(0)
    maximum = Decimal(weight) / 2
    return {
        'weight': weight, 'maximum': maximum, 'total': total, 'completed': completed,
        'incomplete': total - completed, 'completion': 100 * execution, 'score': maximum * execution,
        'applied_weight': applied_weight, 'completed_weight': completed_weight,
    }


@login_required
@require_GET
def planning_cycle_report(request):
    if not (is_council(request.user) or is_administrator(request.user)):
        return HttpResponseForbidden('Acesso reservado à Administração.')

    cycles = list(Cycle.objects.select_related('domain').order_by('-end_date', '-pk'))
    requested_cycle = request.GET.get('cycle')
    if requested_cycle:
        cycle = next((item for item in cycles if str(item.pk) == requested_cycle), None)
        if cycle is None:
            raise Http404('Ciclo não encontrado.')
    else:
        cycle = next((item for item in cycles if not item.is_open), cycles[0] if cycles else None)

    components = []
    units = []
    impact_tables = []
    if cycle:
        institutional = InstitutionalObjective.objects.filter(cycle=cycle).order_by()
        departmental = DepartmentObjective.objects.filter(institutional_objective__in=institutional).order_by()
        individual = IndividualObjective.objects.filter(department_objective__in=departmental).order_by()
        organizational_outcomes = [
            (status_code == 'completed', 1)
            for status_code in institutional.values_list('domain__code', flat=True)
        ]
        departmental_outcomes = []
        individual_outcomes = []
        unit_outcomes = {}
        for unit_id, name, status_code, percentage in departmental.values_list(
            'department_id', 'department__name', 'domain__code', 'percentagem',
        ):
            outcome = (status_code == 'completed', percentage)
            departmental_outcomes.append(outcome)
            unit_outcomes.setdefault((unit_id, name), ([], []))[0].append(outcome)
        for unit_id, name, status_code, percentage in individual.values_list(
            'department_objective__department_id', 'department_objective__department__name', 'domain__code', 'percentagem',
        ):
            unit_key = (unit_id, name)
            outcome = (status_code == 'completed', percentage)
            individual_outcomes.append(outcome)
            unit_outcomes.setdefault(unit_key, ([], []))[1].append(outcome)

        components = [
            {'label': label, **planning_objective_summary(outcomes, weight)}
            for label, outcomes, weight in (
                ('Organizacionais (CA)', organizational_outcomes, 5),
                ('Departamentais / Unidade', departmental_outcomes, 20),
                ('Individuais', individual_outcomes, 75),
            )
        ]
        for component in components:
            component['point_gap'] = component['maximum'] - component['score']
        departmental_global, individual_global = components[1:]
        departmental_impact, individual_impact, combined_impact = [], [], []
        for unit_id, name in sorted(unit_outcomes, key=lambda unit: (unit[0] is None, (unit[1] or '').casefold(), unit[0] or 0)):
            department_tasks, individual_tasks = unit_outcomes[unit_id, name]
            department_summary = planning_objective_summary(department_tasks, 20)
            individual_summary = planning_objective_summary(individual_tasks, 75)
            total = department_summary['total'] + individual_summary['total']
            completed = department_summary['completed'] + individual_summary['completed']
            unit_name = name or 'Sem unidade atribuída'
            impact_rows = []
            for unit_summary, global_summary, impact in (
                (department_summary, departmental_global, departmental_impact),
                (individual_summary, individual_global, individual_impact),
            ):
                if not unit_summary['total']:
                    continue
                global_weight = global_summary['applied_weight']
                factor = global_summary['maximum'] / global_weight if global_weight else Decimal(0)
                completed_weight = unit_summary['completed_weight']
                row = {
                    'name': unit_name, 'total': unit_summary['total'], 'completed': unit_summary['completed'],
                    'incomplete': unit_summary['incomplete'], 'obtained': completed_weight * factor,
                    'pending': (unit_summary['applied_weight'] - completed_weight) * factor,
                }
                impact.append(row)
                impact_rows.append(row)
            combined_impact.append({
                'name': unit_name, 'total': total, 'completed': completed, 'incomplete': total - completed,
                'obtained': sum(row['obtained'] for row in impact_rows),
                'pending': sum(row['pending'] for row in impact_rows),
            })
            units.append({
                'name': unit_name,
                'total': total,
                'department_total': department_summary['total'],
                'individual_total': individual_summary['total'],
            })
        for title, rows, summaries in (
            ('Objetivos departamentais', departmental_impact, [departmental_global]),
            ('Objetivos individuais', individual_impact, [individual_global]),
            ('Impacto combinado das unidades', combined_impact, components[1:]),
        ):
            rows.sort(key=lambda row: (-row['pending'], -row['incomplete']))
            totals = {key: sum(row[key] for row in rows) for key in ('total', 'completed', 'incomplete', 'obtained', 'pending')}
            for row in rows:
                row['pending_share'] = row['pending'] * 100 / totals['pending'] if totals['pending'] else Decimal(0)
            impact_tables.append({
                'title': title, 'rows': rows, 'totals': totals,
                'maximum': sum(summary['maximum'] for summary in summaries),
                'unallocated': sum(summary['maximum'] for summary in summaries if not summary['applied_weight']),
            })
    planning_score = sum(component['score'] for component in components)
    distribution_total = sum(unit['total'] for unit in units)
    distribution = []
    slice_end = Decimal(0)
    palette = ('#15578e', '#15a4aa', '#7739b2', '#d26716', '#bd3684', '#427d3d')
    for index, unit in enumerate(sorted(units, key=lambda item: (-item['total'], item['name'].casefold()))):
        slice_start = slice_end
        share = Decimal(unit['total']) * 100 / distribution_total
        slice_end = slice_start + share if index < len(units) - 1 else Decimal(100)
        distribution.append({
            'unit': unit, 'share': share, 'color': palette[index % len(palette)],
            'start': slice_start, 'end': slice_end,
        })
    total_objectives = sum(component['total'] for component in components)
    completed_objectives = sum(component['completed'] for component in components)
    return render(request, 'administracao/planning_cycle_report.html', {
        'cycles': cycles, 'cycle': cycle, 'components': components, 'units': units,
        'planning_score': planning_score,
        'total_objectives': total_objectives, 'completed_objectives': completed_objectives,
        'incomplete_objectives': total_objectives - completed_objectives,
        'completion_rate': Decimal(completed_objectives) * 100 / total_objectives if total_objectives else 0,
        'planning_gap': Decimal(50) - planning_score,
        'impact_tables': impact_tables,
        'unit_distribution': distribution, 'distribution_total': distribution_total,
    })


@login_required
@require_POST
def system_notifications_mark_read(request):
    keys = [key[:200] for key in request.POST.getlist('keys') if key.strip()]
    if not keys:
        return JsonResponse({'marked': 0})

    from .notification_center import administration_notifications, department_notifications

    if is_council(request.user):
        current_notifications = administration_notifications(request.user)
    elif is_manager(request.user) or is_hr(request.user):
        current_notifications = department_notifications(request.user)
    else:
        current_notifications = []

    allowed_keys = {item['key'] for item in current_notifications}
    keys = list(dict.fromkeys(key for key in keys if key in allowed_keys))
    SystemNotificationRead.objects.bulk_create(
        [
            SystemNotificationRead(user=request.user, notification_key=key)
            for key in keys
        ],
        ignore_conflicts=True,
    )
    return JsonResponse({'marked': len(keys)})


def individual_objective_dates(request):
    """Valida e devolve o período informado para um objetivo individual."""
    start_value = request.POST.get('start_date', '').strip()
    end_value = request.POST.get('end_date', '').strip()
    if not start_value or not end_value:
        return None, None, 'Indique as datas de início e fim.'
    try:
        start_date = date.fromisoformat(start_value)
        end_date = date.fromisoformat(end_value)
    except ValueError:
        return None, None, 'Indique datas válidas.'
    if end_date < start_date:
        return None, None, 'A data de fim não pode ser anterior à data de início.'
    return start_date, end_date, None


def validate_individual_dates_within_cycle(start_date, end_date, cycle):
    """Garante que a tarefa individual decorre inteiramente dentro do ciclo."""
    if start_date <= cycle.start_date or end_date >= cycle.end_date:
        return (
            'A data de início deve ser posterior ao início do ciclo e a data de fim '
            f'deve ser anterior ao encerramento do ciclo ({cycle.start_date:%d/%m/%Y} a '
            f'{cycle.end_date:%d/%m/%Y}).'
        )
    return None


def cycle_dates(request, not_before=None):
    """Valida que o ciclo possui um intervalo cronológico válido."""
    start_value = request.POST.get('start_date', '').strip()
    end_value = request.POST.get('end_date', '').strip()
    if not start_value or not end_value:
        return None, None, 'Indique as datas de início e de encerramento.'
    try:
        start_date = date.fromisoformat(start_value)
        end_date = date.fromisoformat(end_value)
    except ValueError:
        return None, None, 'Indique datas válidas para o ciclo.'
    if not_before and start_date < not_before:
        return None, None, 'A data de início não pode ser anterior à data atual.'
    if start_date >= end_date:
        return None, None, 'A data de encerramento deve ser posterior à data de início.'
    return start_date, end_date, None


def individual_objective_percentage(request):
    """Valida a percentagem atribuída ao objetivo individual."""
    value = request.POST.get('percentagem', '').strip().replace(',', '.')
    if not value:
        return None, 'Indique a percentagem aplicada na tarefa.'
    try:
        percentage = Decimal(value)
    except InvalidOperation:
        return None, 'Indique uma percentagem válida.'
    if percentage <= 0 or percentage > 100:
        return None, 'A percentagem deve ser maior que 0 e não pode ultrapassar 100.'
    if percentage.as_tuple().exponent < -2:
        return None, 'A percentagem pode ter no máximo duas casas decimais.'
    return percentage, None


def available_individual_percentage(
    department_objective,
    planner,
    exclude_objective_id=None,
):
    """Saldo percentual ainda disponível num objetivo departamental."""
    planning_for_managers = is_council(planner)
    assignee_group = 'Gestor' if planning_for_managers else 'Colaborador'
    budget = department_objective.percentagem if planning_for_managers else Decimal('100')
    objectives = IndividualObjective.objects.filter(
        department_objective=department_objective,
        user__groups__name=assignee_group,
    ).distinct()
    if exclude_objective_id:
        objectives = objectives.exclude(pk=exclude_objective_id)
    distributed = objectives.aggregate(total=Sum('percentagem'))['total'] or Decimal('0')
    return max(Decimal('0'), budget - distributed)


def validate_available_individual_percentage(
    department_objective,
    percentage,
    planner,
    exclude_objective_id=None,
):
    available = available_individual_percentage(
        department_objective,
        planner,
        exclude_objective_id=exclude_objective_id,
    )
    if percentage > available:
        return (
            f'A percentagem indicada ultrapassa o saldo disponível. '
            f'Pode distribuir no máximo {available:.2f}% neste objetivo departamental.'
        )
    return None


def available_department_percentage(institutional_objective, department, exclude_objective_id=None):
    """Saldo do departamento para o objetivo institucional indicado."""
    objectives = DepartmentObjective.objects.filter(
        institutional_objective=institutional_objective,
        department=department,
    )
    if exclude_objective_id:
        objectives = objectives.exclude(pk=exclude_objective_id)
    distributed = objectives.aggregate(total=Sum('percentagem'))['total'] or Decimal('0')
    return max(Decimal('0'), Decimal('100') - distributed)


def validate_available_department_percentage(
    institutional_objective, percentage, department, exclude_objective_id=None,
):
    if percentage is None or percentage <= 0:
        return 'A percentagem aplicada deve ser maior que 0%.'
    available = available_department_percentage(
        institutional_objective, department, exclude_objective_id=exclude_objective_id,
    )
    if percentage > available:
        return (
            f'A percentagem indicada ultrapassa o saldo disponível. '
            f'Pode distribuir no máximo {available:.2f}% neste objetivo institucional.'
        )
    return None


def cycle_domain_for_type(domain_type):
    """Compatibilidade: 1 representa aberto e 2 representa encerrado."""
    return get_domain('cycle', 'active' if int(domain_type) == 1 else 'closed')


def block_closed_cycle(request, cycle):
    """Regista a mensagem comum e informa se o ciclo está bloqueado."""
    if cycle.automatic_status != 'closed' or can_bypass_cycle_lock(request.user):
        return False
    messages.error(
        request,
        'Este ciclo está encerrado. Os objetivos e tarefas estão disponíveis apenas para consulta.',
    )
    return True


def can_bypass_cycle_lock(user):
    """Administração mantém poderes de gestão mesmo após o fecho do ciclo."""
    return user.is_authenticated and (
        user.is_superuser
        or user.groups.filter(
            name__in=['Administrador', 'Conselho de Administração']
        ).exists()
    )


def cycle_list_context(request):
    years = list(Cycle.objects.order_by('-year').values_list('year', flat=True).distinct())
    selected_year = request.GET.get('year', '').strip()
    cycles = Cycle.objects.all().order_by('-start_date', '-year')
    if selected_year.isdigit() and int(selected_year) in years:
        cycles = cycles.filter(year=int(selected_year))
    else:
        selected_year = ''
    return {
        'cycles': paginate_records(request, cycles),
        'years': years,
        'selected_year': selected_year,
        'current_year': timezone.localdate().year,
        'current_date': timezone.localdate(),
    }


def is_management(user):
    return user.is_superuser or user.groups.filter(name__in=['Administrador', 'Gestor']).exists()


def is_administrator(user):
    """Administração operacional; não inclui Conselho, RH ou Gestor."""
    return user.is_authenticated and (
        user.is_superuser or user.groups.filter(name='Administrador').exists()
    )


def is_council(user):
    return user.is_superuser or user.groups.filter(name='Conselho de Administração').exists()


def is_hr(user):
    return user.is_authenticated and not user.is_superuser and user.groups.filter(name='RH').exists()


def can_manage_institutional_objectives(user):
    return user.is_authenticated and (
        user.is_superuser
        or is_council(user)
        or user.groups.filter(name='Administrador').exists()
    )


def can_manage_cycles(user):
    return user.is_authenticated and (
        user.is_superuser
        or is_council(user)
        or user.groups.filter(name='Administrador').exists()
    )


def is_manager(user):
    return (
        user.is_authenticated
        and not user.is_superuser
        and not is_council(user)
        and user.groups.filter(name='Gestor').exists()
    )


def can_manage_operational_objectives(user):
    return user.is_authenticated and (
        user.is_superuser
        or is_council(user)
        or is_hr(user)
        or user.groups.filter(name__in=['Administrador', 'Gestor']).exists()
    )


def can_manage_department_objectives(user):
    return user.is_authenticated and (
        user.is_superuser
        or is_hr(user)
        or user.groups.filter(name__in=['Administrador', 'Gestor']).exists()
    )


def user_department(user):
    profile = UserDepartment.objects.select_related('department').filter(user=user).first()
    return profile.department if profile else None


def is_collaborator(user):
    return user.groups.filter(name='Colaborador').exists()


def objective_department_for_request(request, department_objective):
    """Completa objetivos antigos que ainda não tinham departamento gravado."""
    if department_objective.department_id:
        return department_objective.department
    department = user_department(request.user)
    if department:
        department_objective.department = department
        department_objective.save(update_fields=['department', 'date_update'])
    return department


def department_objectives_for_user(user, queryset=None):
    queryset = queryset if queryset is not None else DepartmentObjective.objects.all()
    if not (is_hr(user) or is_manager(user)):
        return queryset
    department = user_department(user)
    return queryset.filter(department=department) if department else queryset.none()


def approved_department_objectives_for_user(user, queryset=None):
    queryset = queryset if queryset is not None else DepartmentObjective.objects.all()
    latest_approval = AprovacaoTarefa.objects.filter(
        department_objective_id=OuterRef('pk')
    ).order_by('-date_created', '-id')
    return department_objectives_for_user(user, queryset).annotate(
        latest_approval_description=Subquery(
            latest_approval.values('domain__description')[:1]
        )
    ).filter(
        latest_approval_description__iexact='Aprovado',
    )


def individual_objectives_for_user(user, queryset=None):
    queryset = queryset if queryset is not None else IndividualObjective.objects.all()
    if is_council(user):
        return queryset.filter(user__groups__name='Gestor').distinct()
    if not (is_hr(user) or is_manager(user)):
        return queryset
    department = user_department(user)
    return queryset.filter(department_objective__department=department) if department else queryset.none()


def collaborators_for_user(user, queryset=None):
    queryset = queryset if queryset is not None else get_user_model().objects.filter(
        is_active=True, groups__name='Colaborador'
    )
    if not (is_hr(user) or is_manager(user)):
        return queryset
    department = user_department(user)
    return queryset.filter(department_profile__department=department) if department else queryset.none()


def individual_assignees_for_user(user):
    queryset = get_user_model().objects.filter(is_active=True).select_related(
        'department_profile__department'
    ).distinct().order_by('first_name', 'username')
    if is_council(user):
        return queryset.filter(groups__name='Gestor')
    return collaborators_for_user(
        user,
        queryset.filter(groups__name='Colaborador'),
    )


def can_receive_individual_objective(planner, assignee):
    expected_group = 'Gestor' if is_council(planner) else 'Colaborador'
    return assignee.groups.filter(name=expected_group).exists()


def get_department_summaries():
    summaries = []
    departments = Department.objects.prefetch_related(
        'users__user__groups', 'objectives__individual_objectives',
        'objectives__institutional_objective__cycle'
    )
    for department in departments:
        department_objectives = list(department.objectives.all())
        department_objective_count = len(department_objectives)
        completed_department_objective_count = sum(
            objective.automatic_status == 'completed' for objective in department_objectives
        )
        individual_objective_count = sum(
            objective.individual_objectives.count()
            for objective in department_objectives
        )
        collaborators = [
            profile.user for profile in department.users.all()
            if any(group.name == 'Colaborador' for group in profile.user.groups.all())
        ]
        if department_objective_count or collaborators:
            summaries.append({
                'department': department,
                'department_objective_count': department_objective_count,
                'completed_department_objective_count': completed_department_objective_count,
                'department_completion_percentage': (
                    round(completed_department_objective_count * 100 / department_objective_count)
                    if department_objective_count else 0
                ),
                'individual_objective_count': individual_objective_count,
                'collaborators': collaborators,
            })
    return summaries


def get_current_cycle_monthly_progress(cycle, department=None):
    """Evolução mensal acumulada dos objetivos concluídos no ciclo atual."""
    if not cycle:
        return [], ''

    objectives_queryset = DepartmentObjective.objects.filter(
        institutional_objective__cycle=cycle
    )
    if department:
        objectives_queryset = objectives_queryset.filter(department=department)
    objectives = list(objectives_queryset.select_related('domain').only('domain', 'date_update'))
    total = len(objectives)
    today = timezone.localdate()
    last_date = min(today, cycle.end_date)
    if last_date < cycle.start_date:
        return [], ''

    month_names = ('Jan', 'Fev', 'Mar', 'Abr', 'Mai', 'Jun', 'Jul', 'Ago', 'Set', 'Out', 'Nov', 'Dez')
    cursor = date(cycle.start_date.year, cycle.start_date.month, 1)
    progress = []
    while cursor <= last_date:
        month_end = date(cursor.year, cursor.month, calendar.monthrange(cursor.year, cursor.month)[1])
        reference_date = min(month_end, last_date)
        completed = sum(
            objective.automatic_status == 'completed' and objective.date_update.date() <= reference_date
            for objective in objectives
        )
        progress.append({
            'label': f'{month_names[cursor.month - 1]} {cursor.year}',
            'month': month_names[cursor.month - 1],
            'total': total,
            'completed': completed,
            'percentage': round(completed * 100 / total) if total else 0,
        })
        cursor = date(cursor.year + (cursor.month == 12), (cursor.month % 12) + 1, 1)

    # Coordenadas para o gráfico SVG: margem horizontal de 48 a 760 e eixo Y de 172 a 42.
    count = len(progress)
    for index, item in enumerate(progress):
        item['svg_x'] = 404 if count == 1 else round(48 + index * 712 / (count - 1))
        item['svg_y'] = 172 - round(item['percentage'] * 1.3)
    points = ' '.join(f"{item['svg_x']},{item['svg_y']}" for item in progress)
    return progress, points


def get_institutional_cycle_monthly_progress(cycle):
    """Evolução mensal acumulada dos objetivos institucionais concluídos."""
    if not cycle:
        return [], ''

    objectives = list(InstitutionalObjective.objects.filter(
        cycle=cycle
    ).select_related('domain').only('domain', 'date_update'))
    total = len(objectives)
    today = timezone.localdate()
    last_date = min(today, cycle.end_date)
    if last_date < cycle.start_date:
        return [], ''

    month_names = ('Jan', 'Fev', 'Mar', 'Abr', 'Mai', 'Jun', 'Jul', 'Ago', 'Set', 'Out', 'Nov', 'Dez')
    cursor = date(cycle.start_date.year, cycle.start_date.month, 1)
    progress = []
    while cursor <= last_date:
        month_end = date(cursor.year, cursor.month, calendar.monthrange(cursor.year, cursor.month)[1])
        reference_date = min(month_end, last_date)
        completed = sum(
            objective.status == 'completed' and objective.date_update.date() <= reference_date
            for objective in objectives
        )
        progress.append({
            'label': f'{month_names[cursor.month - 1]} {cursor.year}',
            'month': month_names[cursor.month - 1],
            'total': total,
            'completed': completed,
            'percentage': round(completed * 100 / total) if total else 0,
        })
        cursor = date(cursor.year + (cursor.month == 12), (cursor.month % 12) + 1, 1)

    count = len(progress)
    for index, item in enumerate(progress):
        item['svg_x'] = 404 if count == 1 else round(48 + index * 712 / (count - 1))
        item['svg_y'] = 172 - round(item['percentage'] * 1.3)
    points = ' '.join(f"{item['svg_x']},{item['svg_y']}" for item in progress)
    return progress, points


def get_manager_monthly_progress(cycle, department):
    """Evolução mensal dos objetivos individuais do departamento do gestor."""
    if not cycle or not department:
        return [], ''

    objectives = list(IndividualObjective.objects.filter(
        department_objective__department=department,
        department_objective__institutional_objective__cycle=cycle,
    ).select_related('domain').only('domain', 'date_update'))
    total = len(objectives)
    today = timezone.localdate()
    last_date = min(today, cycle.end_date)
    if last_date < cycle.start_date:
        return [], ''

    month_names = ('Jan', 'Fev', 'Mar', 'Abr', 'Mai', 'Jun', 'Jul', 'Ago', 'Set', 'Out', 'Nov', 'Dez')
    cursor = date(cycle.start_date.year, cycle.start_date.month, 1)
    progress = []
    while cursor <= last_date:
        month_end = date(cursor.year, cursor.month, calendar.monthrange(cursor.year, cursor.month)[1])
        reference_date = min(month_end, last_date)
        completed = sum(
            objective.automatic_status == 'completed' and objective.date_update.date() <= reference_date
            for objective in objectives
        )
        progress.append({
            'label': f'{month_names[cursor.month - 1]} {cursor.year}',
            'month': month_names[cursor.month - 1],
            'total': total,
            'completed': completed,
            'percentage': round(completed * 100 / total) if total else 0,
        })
        cursor = date(cursor.year + (cursor.month == 12), (cursor.month % 12) + 1, 1)

    count = len(progress)
    for index, item in enumerate(progress):
        item['svg_x'] = 404 if count == 1 else round(48 + index * 712 / (count - 1))
        item['svg_y'] = 172 - round(item['percentage'] * 1.3)
    points = ' '.join(f"{item['svg_x']},{item['svg_y']}" for item in progress)
    return progress, points


def can_plan(user):
    return is_management(user) or is_council(user)


def management_required(view):
    @login_required
    def wrapped(request, *args, **kwargs):
        if not is_management(request.user):
            messages.error(request, 'Seu nível de acesso não permite criar ciclos.')
            return redirect('menu_home')
        return view(request, *args, **kwargs)
    return wrapped


def planning_required(view):
    @login_required
    def wrapped(request, *args, **kwargs):
        if not can_plan(request.user):
            messages.error(request, 'Seu nível de acesso não permite definir ciclos e objetivos organizacionais.')
            return redirect('menu_home')
        return view(request, *args, **kwargs)
    return wrapped


def objective_write_required(view):
    """Permite gerir objetivos departamentais e individuais aos perfis autorizados."""
    @login_required
    def wrapped(request, *args, **kwargs):
        if not can_manage_operational_objectives(request.user):
            messages.error(request, 'Acesso apenas de consulta a estes objetivos.')
            return redirect('menu_home')
        return view(request, *args, **kwargs)
    return wrapped


def department_objective_write_required(view):
    """Permite gerir objetivos departamentais aos perfis autorizados."""
    @login_required
    def wrapped(request, *args, **kwargs):
        if not can_manage_department_objectives(request.user):
            messages.error(request, 'Acesso apenas de consulta aos objetivos departamentais.')
            return redirect('menu_home')
        return view(request, *args, **kwargs)
    return wrapped


@login_required
def menu_home(request):
    if not request.user.is_superuser and not request.user.groups.exists():
        return render(request, 'access/no_group.html', status=403)

    if is_manager(request.user):
        manager_department = user_department(request.user)
        department_objectives = DepartmentObjective.objects.select_related(
            'institutional_objective__cycle', 'department'
        ).order_by('-date_created')
        individual_objectives = IndividualObjective.objects.select_related(
            'department_objective__institutional_objective__cycle', 'user'
        ).order_by('-date_created')
        if manager_department:
            department_objectives = department_objectives.filter(department=manager_department)
            individual_objectives = individual_objectives.filter(
                department_objective__department=manager_department
            )
        else:
            department_objectives = department_objectives.none()
            individual_objectives = individual_objectives.none()

        department_objective_list = list(department_objectives)
        individual_objective_list = list(individual_objectives)
        collaborators = get_user_model().objects.filter(
            is_active=True,
            groups__name='Colaborador',
            department_profile__department=manager_department,
        ).distinct().order_by('first_name', 'username') if manager_department else []
        collaborator_progress = []
        for collaborator in collaborators:
            objectives_for_collaborator = [
                objective for objective in individual_objective_list
                if objective.user_id == collaborator.id
            ]
            total = len(objectives_for_collaborator)
            completed = sum(
                objective.automatic_status == 'completed'
                for objective in objectives_for_collaborator
            )
            collaborator_progress.append({
                'user': collaborator,
                'total': total,
                'completed': completed,
                'percentage': round(completed * 100 / total) if total else 0,
            })
        department_progress_total = len(department_objective_list)
        department_progress_completed = sum(
            objective.automatic_status == 'completed'
            for objective in department_objective_list
        )
        department_progress_percentage = round(
            department_progress_completed * 100 / department_progress_total
        ) if department_progress_total else 0
        progress_total = len(individual_objective_list)
        progress_completed = sum(
            objective.automatic_status == 'completed'
            for objective in individual_objective_list
        )
        progress_percentage = round(progress_completed * 100 / progress_total) if progress_total else 0
        active_cycle = Cycle.objects.filter(
            start_date__lte=timezone.localdate(), end_date__gte=timezone.localdate()
        ).order_by('-start_date').first()
        monthly_manager_progress, monthly_manager_points = get_manager_monthly_progress(
            active_cycle, manager_department
        )
        return render(request, 'gestor/dashboard.html', {
            'active_cycle': active_cycle,
            'department_total': len(department_objective_list),
            'individual_total': len(individual_objective_list),
            'active_department_total': sum(item.automatic_status == 'active' for item in department_objective_list),
            'active_individual_total': sum(item.automatic_status == 'active' for item in individual_objective_list),
            'department_objectives': department_objective_list[:3],
            'department_progress_total': department_progress_total,
            'department_progress_completed': department_progress_completed,
            'department_progress_pending': department_progress_total - department_progress_completed,
            'department_progress_percentage': department_progress_percentage,
            'individual_objectives': individual_objective_list[:5],
            'manager_department': manager_department,
            'collaborator_progress': collaborator_progress,
            'progress_total': progress_total,
            'progress_completed': progress_completed,
            'progress_pending': progress_total - progress_completed,
            'progress_percentage': progress_percentage,
            'monthly_manager_progress': monthly_manager_progress,
            'monthly_manager_points': monthly_manager_points,
        })

    if is_hr(request.user):
        rh_department = user_department(request.user)
        cycles = Cycle.objects.all()
        active_cycle = next((cycle for cycle in cycles if cycle.automatic_status == 'active'), None)
        rh_department_objectives = list(
            department_objectives_for_user(
                request.user,
                DepartmentObjective.objects.select_related(
                    'institutional_objective__cycle', 'department', 'domain'
                ).order_by('-date_created'),
            )
        )
        rh_individual_objectives = list(
            individual_objectives_for_user(
                request.user,
                IndividualObjective.objects.select_related(
                    'department_objective', 'user', 'domain'
                ).order_by('-date_created'),
            )
        )
        rh_collaborators = list(collaborators_for_user(request.user).order_by('first_name', 'username'))
        collaborator_progress = []
        for collaborator in rh_collaborators:
            collaborator_objectives = [
                objective for objective in rh_individual_objectives
                if objective.user_id == collaborator.id
            ]
            collaborator_total = len(collaborator_objectives)
            collaborator_completed = sum(
                objective.automatic_status == 'completed'
                for objective in collaborator_objectives
            )
            collaborator_progress.append({
                'user': collaborator,
                'total': collaborator_total,
                'completed': collaborator_completed,
                'percentage': round(collaborator_completed * 100 / collaborator_total)
                if collaborator_total else 0,
            })
        institutional_objective_list = list(
            InstitutionalObjective.objects.select_related('cycle', 'domain')
            .order_by('-date_created')
        )
        institutional_dashboard_objectives = institutional_objective_list[:3]
        institutional_active_count = sum(
            item.automatic_status == 'active'
            for item in institutional_objective_list
        )
        institutional_completed_count = sum(
            item.automatic_status == 'completed'
            for item in institutional_objective_list
        )
        institutional_total = len(institutional_objective_list)
        department_total = len(rh_department_objectives)
        department_completed = sum(
            item.automatic_status == 'completed' for item in rh_department_objectives
        )
        individual_total = len(rh_individual_objectives)
        individual_completed = sum(
            item.automatic_status == 'completed' for item in rh_individual_objectives
        )
        monthly_manager_progress, monthly_manager_points = (
            get_manager_monthly_progress(active_cycle, rh_department)
            if active_cycle and rh_department else ([], '')
        )
        return render(request, 'rh/dashboard.html', {
            'active_cycle': active_cycle,
            'cycles_count': cycles.count(),
            'department_total': department_total,
            'department_completed': department_completed,
            'department_pending': department_total - department_completed,
            'department_completion_percentage': round(
                department_completed * 100 / department_total
            ) if department_total else 0,
            'institutional_count': InstitutionalObjective.objects.count(),
            'individual_count': individual_total,
            'individual_total': individual_total,
            'active_department_total': sum(
                item.automatic_status == 'active' for item in rh_department_objectives
            ),
            'active_individual_total': sum(
                item.automatic_status == 'active' for item in rh_individual_objectives
            ),
            'department_objectives': rh_department_objectives[:3],
            'department_progress_total': department_total,
            'department_progress_completed': department_completed,
            'department_progress_pending': department_total - department_completed,
            'department_progress_percentage': round(
                department_completed * 100 / department_total
            ) if department_total else 0,
            'collaborator_progress': collaborator_progress,
            'progress_total': individual_total,
            'progress_completed': individual_completed,
            'progress_pending': individual_total - individual_completed,
            'progress_percentage': round(
                individual_completed * 100 / individual_total
            ) if individual_total else 0,
            'institutional_dashboard_objectives': institutional_dashboard_objectives,
            'institutional_total': institutional_total,
            'institutional_active_count': institutional_active_count,
            'institutional_completed_count': institutional_completed_count,
            'institutional_active_percentage': round(
                institutional_completed_count * 100 / institutional_total
            ) if institutional_total else 0,
            'monthly_manager_progress': monthly_manager_progress,
            'monthly_manager_points': monthly_manager_points,
        })

    if is_collaborator(request.user):
        collaborator_department = user_department(request.user)
        tasks = IndividualObjective.objects.select_related(
            'department_objective__institutional_objective__cycle',
            'department_objective__department',
        ).prefetch_related('occurrence_records').filter(user=request.user).order_by('end_date', '-date_created')
        if collaborator_department:
            tasks = tasks.filter(department_objective__department=collaborator_department)
        else:
            tasks = tasks.none()
        task_list = list(tasks)
        pending_tasks = [task for task in task_list if task.automatic_status != 'completed']
        completed_tasks = [task for task in task_list if task.automatic_status == 'completed']
        task_filter = request.GET.get('status', 'all')
        if task_filter not in {'all', 'active', 'completed'}:
            task_filter = 'all'
        if task_filter == 'active':
            filtered_tasks = pending_tasks
        elif task_filter == 'completed':
            filtered_tasks = completed_tasks
        else:
            filtered_tasks = task_list
        filtered_tasks = paginate_records(request, filtered_tasks)
        return render(request, 'colaborador/dashboard.html', {
            'collaborator_department': collaborator_department,
            'tasks': filtered_tasks,
            'task_filter': task_filter,
            'pending_total': len(pending_tasks),
            'completed_total': len(completed_tasks),
            'task_total': len(task_list),
        })

    cycles = Cycle.objects.all()
    active_cycle = next((cycle for cycle in cycles if cycle.automatic_status == 'active'), None)
    institutional_objectives = list(
        InstitutionalObjective.objects.select_related('cycle', 'domain').order_by('-date_created')
    )
    institutional_active_count = sum(
        item.automatic_status == 'active' for item in institutional_objectives
    )
    institutional_completed_count = sum(
        item.automatic_status == 'completed' for item in institutional_objectives
    )
    institutional_total = institutional_active_count + institutional_completed_count
    department_objectives = list(
        DepartmentObjective.objects.select_related('institutional_objective', 'domain')
    )
    active_objectives_count = sum(
        item.automatic_status == 'active' for item in department_objectives
    )
    completed_objectives_count = sum(
        item.automatic_status == 'completed' for item in department_objectives
    )
    objective_total = active_objectives_count + completed_objectives_count
    level_chart = [
        {'label': 'Institucionais', 'value': InstitutionalObjective.objects.count(), 'color': 'institutional'},
        {'label': 'Departamentais', 'value': DepartmentObjective.objects.count(), 'color': 'departmental'},
        {'label': 'Individuais', 'value': IndividualObjective.objects.count(), 'color': 'individual'},
    ]
    level_total = sum(item['value'] for item in level_chart)
    for item in level_chart:
        item['percentage'] = round(item['value'] * 100 / level_total) if level_total else 0
    department_chart = []
    for item in InstitutionalObjective.objects.all().prefetch_related('department_objectives'):
        total = item.department_objectives.count()
        if total:
            department_chart.append({'label': item.description, 'value': total, 'percentage': round(total * 100 / max(DepartmentObjective.objects.count(), 1))})
    department_chart.sort(key=lambda item: item['value'], reverse=True)
    council_department_summaries = get_department_summaries() if is_council(request.user) else []
    department_objective_total = sum(
        item['department_objective_count'] for item in council_department_summaries
    )
    department_distribution = [
        {
            'label': item['department'].name,
            'value': item['department_objective_count'],
            'percentage': round(item['department_objective_count'] * 100 / department_objective_total),
        }
        for item in council_department_summaries
        if item['department_objective_count']
    ]
    manager_tasks = list(
        IndividualObjective.objects.filter(user__groups__name='Gestor')
        .select_related('user', 'department_objective__department')
        .distinct()
        .order_by('-date_created')
    ) if is_council(request.user) else []
    manager_task_total = len(manager_tasks)
    manager_task_completed = sum(
        task.automatic_status == 'completed' for task in manager_tasks
    )
    manager_task_active = manager_task_total - manager_task_completed
    manager_task_percentage = round(
        manager_task_completed * 100 / manager_task_total
    ) if manager_task_total else 0
    manager_task_distribution = []
    manager_ids = {task.user_id for task in manager_tasks}
    for manager in get_user_model().objects.filter(id__in=manager_ids).order_by('first_name', 'username'):
        assigned_tasks = [task for task in manager_tasks if task.user_id == manager.id]
        total = len(assigned_tasks)
        completed = sum(task.automatic_status == 'completed' for task in assigned_tasks)
        manager_task_distribution.append({
            'manager': manager,
            'total': total,
            'completed': completed,
            'percentage': round(total * 100 / manager_task_total) if manager_task_total else 0,
        })
    monthly_completion_progress, monthly_completion_points = (
        get_institutional_cycle_monthly_progress(active_cycle)
        if is_council(request.user) else ([], '')
    )
    context = {
        'cycles_count': cycles.count(),
        'active_cycle': active_cycle,
        'institutional_count': InstitutionalObjective.objects.count(),
        'institutional_dashboard_objectives': institutional_objectives[:3],
        'institutional_active_count': institutional_active_count,
        'institutional_completed_count': institutional_completed_count,
        'institutional_total': institutional_total,
        'institutional_active_percentage': round(
            institutional_active_count * 100 / institutional_total
        ) if institutional_total else 0,
        'institutional_completed_percentage': round(
            institutional_completed_count * 100 / institutional_total
        ) if institutional_total else 0,
        'departmental_count': DepartmentObjective.objects.count(),
        'individual_count': IndividualObjective.objects.count(),
        'user_count': get_user_model().objects.filter(is_active=True).count(),
        'active_objectives_count': active_objectives_count,
        'completed_objectives_count': completed_objectives_count,
        'objective_total': objective_total,
        'active_percentage': round(active_objectives_count * 100 / objective_total) if objective_total else 0,
        'completed_percentage': round(completed_objectives_count * 100 / objective_total) if objective_total else 0,
        'level_chart': level_chart,
        'level_total': level_total,
        'department_chart': department_chart[:6],
        'department_summaries': council_department_summaries,
        'department_distribution': department_distribution,
        'department_objective_total': department_objective_total,
        'manager_task_distribution': manager_task_distribution,
        'manager_task_total': manager_task_total,
        'manager_task_active': manager_task_active,
        'manager_task_completed': manager_task_completed,
        'manager_task_percentage': manager_task_percentage,
        'monthly_completion_progress': monthly_completion_progress,
        'monthly_completion_points': monthly_completion_points,
    }
    return render(request, 'administracao/dashboard.html', context)


@login_required
def dashboard(request):
    cycle = Cycle.objects.filter(domain__category='cycle', domain__code='active').first()
    cycles = Cycle.objects.all()
    evaluations = Evaluation.objects.filter(cycle=cycle) if cycle else Evaluation.objects.none()
    objectives = Objective.objects.filter(cycle=cycle, category='organizational') if cycle else Objective.objects.none()
    if not is_management(request.user):
        evaluations = evaluations.filter(employee=request.user)
    context = {
        'cycle': cycle,
        'cycles': cycles,
        'phases': PHASES,
        'evaluations': evaluations.select_related('employee', 'evaluator')[:6],
        'objectives': objectives[:5],
        'objectives_count': objectives.count(),
        'total_evaluations': evaluations.count(),
        'pending_count': evaluations.filter(domain__category='evaluation', domain__code='pending').count(),
        'submitted_count': evaluations.filter(domain__category='evaluation', domain__code__in=['submitted', 'validated']).count(),
        'validated_count': evaluations.filter(domain__category='evaluation', domain__code='validated').count(),
        'can_manage': is_management(request.user),
        'can_plan': can_plan(request.user),
    }
    template_name = 'administracao/dashboard_legacy.html' if is_council(request.user) else 'shared/dashboard_legacy.html'
    return render(request, template_name, context)


@login_required
def process_flow(request):
    return render(request, 'shared/process_flow.html', {'phases': PHASES})


@login_required
def planejamento_dashboard(request):
    cycles = Cycle.objects.all().order_by('-start_date')
    return render(request, 'shared/planejamento_dashboard.html', {
        'cycles': paginate_records(request, cycles),
        'cycles_total': cycles.count(),
        'latest_cycle': cycles.first(),
    })


@login_required
def planejamento_ciclo_detail(request, cycle_id):
    cycle = get_object_or_404(Cycle, pk=cycle_id)
    institucionais = InstitutionalObjective.objects.filter(cycle=cycle).order_by('-date_created')
    contexto = {
        'cycle': cycle,
        'institucionais': institucionais,
    }
    return render(request, 'shared/planejamento_ciclo_detail.html', contexto)


@login_required
def planejamento_ciclo_create(request):
    if request.method == 'POST' and not can_manage_cycles(request.user):
        messages.error(request, 'O seu perfil possui apenas acesso de consulta aos ciclos.')
        return redirect('planejamento_ciclo_create')
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        year = timezone.localdate().year
        start_date, end_date, date_error = cycle_dates(
            request,
            not_before=timezone.localdate(),
        )
        form_error = 'Preencha todos os campos do ciclo.' if not name else date_error
        if form_error:
            context = cycle_list_context(request)
            context.update({
                'editing': False,
                'read_only': False,
                'cycle_form_error': form_error,
                'cycle_form_data': request.POST,
                'open_cycle_modal': 'create',
            })
            return render(request, 'administracao/ciclo.html', context, status=400)
        cycle = Cycle.objects.create(
            name=name,
            year=year,
            start_date=start_date,
            end_date=end_date,
            domain=cycle_domain_for_type(1),
            status=request.POST.get('status', 'planned'),
        )
        messages.success(request, f'Ciclo {cycle} criado com sucesso.')
        return redirect('planejamento_ciclo_create')
    context = cycle_list_context(request)
    context.update({'editing': False, 'read_only': not can_manage_cycles(request.user)})
    return render(request, 'administracao/ciclo.html', context)


@login_required
def planejamento_ciclo_edit(request, cycle_id):
    if not can_manage_cycles(request.user):
        messages.error(request, 'O seu perfil possui apenas acesso de consulta aos ciclos.')
        return redirect('planejamento_ciclo_create')
    cycle = get_object_or_404(Cycle, pk=cycle_id)
    if not cycle.domain_id or cycle.domain.category != 'cycle' or cycle.domain.code == 'closed':
        messages.error(request, 'Apenas ciclos abertos podem ser editados.')
        return redirect('planejamento_ciclo_create')
    if request.method == 'POST':
        start_date, end_date, date_error = cycle_dates(
            request,
            not_before=timezone.localdate(),
        )
        if date_error:
            context = cycle_list_context(request)
            context.update({
                'cycle': cycle,
                'editing': True,
                'read_only': False,
                'cycle_form_error': date_error,
                'cycle_form_data': request.POST,
                'edit_error_cycle_id': cycle.id,
                'open_cycle_modal': f'edit-{cycle.id}',
            })
            return render(request, 'administracao/ciclo.html', context, status=400)
        cycle.name = request.POST.get('name', cycle.name).strip()
        cycle.start_date = start_date
        cycle.end_date = end_date
        cycle.status = request.POST.get('status', cycle.status)
        cycle.save()
        messages.success(request, 'Ciclo atualizado com sucesso.')
        return redirect('planejamento_ciclo_create')
    context = cycle_list_context(request)
    context.update({'cycle': cycle, 'editing': True})
    return render(request, 'administracao/ciclo.html', context)


@login_required
def planejamento_ciclo_delete(request, cycle_id):
    if not can_manage_cycles(request.user):
        messages.error(request, 'O seu perfil possui apenas acesso de consulta aos ciclos.')
        return redirect('planejamento_ciclo_create')
    cycle = get_object_or_404(Cycle, pk=cycle_id)
    if not cycle.domain_id or cycle.domain.category != 'cycle' or cycle.domain.code == 'closed':
        messages.error(request, 'Apenas ciclos abertos podem ser eliminados.')
        return redirect('planejamento_ciclo_create')
    if request.method == 'POST':
        cycle.delete()
        messages.success(request, 'Ciclo removido com sucesso.')
        return redirect('planejamento_ciclo_create')
    return redirect('planejamento_ciclo_detail', cycle_id=cycle.id)


@planning_required
def planejamento_ciclo_toggle_status(request, cycle_id):
    if not can_manage_cycles(request.user):
        messages.error(request, 'O seu perfil possui apenas acesso de consulta aos ciclos.')
        return redirect('planejamento_ciclo_create')
    cycle = get_object_or_404(Cycle.objects.select_related('domain'), pk=cycle_id)
    if request.method != 'POST':
        return redirect('planejamento_ciclo_create')

    target_type = request.POST.get('target_type')
    if target_type not in {'1', '2'}:
        messages.error(request, 'Selecione o novo estado do ciclo.')
        return redirect('planejamento_ciclo_create')
    target_type = int(target_type)
    current_type = 1 if cycle.is_open else 2
    if target_type == current_type:
        messages.info(request, 'O ciclo já se encontra nesse estado.')
        return redirect('planejamento_ciclo_create')
    if target_type == 1:
        if not is_administrator(request.user):
            messages.error(request, 'Apenas a Administração pode reabrir um ciclo.')
            return redirect('planejamento_ciclo_create')
        end_value = request.POST.get('new_end_date', '').strip()
        reason = request.POST.get('reopen_reason', '').strip()
        try:
            new_end_date = date.fromisoformat(end_value)
        except (TypeError, ValueError):
            messages.error(request, 'Indique uma nova data de encerramento válida.')
            return redirect('planejamento_ciclo_create')
        minimum_end_date = max(timezone.localdate(), cycle.end_date)
        if new_end_date <= minimum_end_date:
            messages.error(
                request,
                'A nova data deve ser posterior à data atual e à data de encerramento anterior.',
            )
            return redirect('planejamento_ciclo_create')
        if not reason:
            messages.error(request, 'Indique a justificação para reabrir o ciclo.')
            return redirect('planejamento_ciclo_create')
        if len(reason) > 500:
            messages.error(request, 'A justificação não pode ultrapassar 500 caracteres.')
            return redirect('planejamento_ciclo_create')
        previous_end_date = cycle.end_date
        cycle.end_date = new_end_date
        cycle._audit_description = (
            f'Ciclo reaberto e prorrogado de {previous_end_date:%d/%m/%Y} para '
            f'{new_end_date:%d/%m/%Y}. Justificação: {reason}'
        )
    cycle.domain = cycle_domain_for_type(target_type)
    update_fields = ['domain']
    if target_type == 1:
        update_fields.append('end_date')
    cycle.save(update_fields=update_fields)
    action = 'concluído' if target_type == 2 else 'reaberto'
    messages.success(request, f'Ciclo {action} com sucesso.')
    return redirect('planejamento_ciclo_create')


@login_required
def planejamento_objetivo_institucional_menu(request):
    cycles = list(Cycle.objects.all().order_by('-start_date', '-year'))
    current_cycle = next((cycle for cycle in cycles if cycle.automatic_status == 'active'), None)
    if current_cycle:
        cycles.remove(current_cycle)
        cycles.insert(0, current_cycle)
    read_only = not can_manage_institutional_objectives(request.user)
    if request.method == 'POST' and read_only:
        messages.error(request, 'O grupo Administração possui apenas acesso de consulta aos objetivos institucionais.')
        return redirect('planejamento_objetivo_institucional_menu')
    if request.method == 'POST':
        description = request.POST.get('description', '').strip()
        if not description:
            messages.error(request, 'Descreva o objetivo institucional.')
            return redirect('planejamento_objetivo_institucional_menu')
        if not current_cycle:
            messages.error(request, 'Não existe um ciclo em andamento para associar o objetivo.')
            return redirect('planejamento_objetivo_institucional_menu')
        InstitutionalObjective.objects.create(cycle=current_cycle, description=description, status='active')
        messages.success(request, 'Objetivo institucional criado.')
        return redirect('planejamento_objetivo_institucional_menu')
    years = list(
        InstitutionalObjective.objects.order_by('-cycle__year')
        .values_list('cycle__year', flat=True)
        .distinct()
    )
    selected_year = request.GET.get('year', '').strip()
    objetivos = InstitutionalObjective.objects.select_related('cycle', 'domain').order_by('-date_created')
    if selected_year.isdigit() and int(selected_year) in years:
        objetivos = objetivos.filter(cycle__year=int(selected_year))
    else:
        selected_year = ''
    objetivos = paginate_records(request, objetivos)
    return render(request, 'administracao/objetivo_institucional.html', {
        'objetivos': objetivos,
        'cycles': cycles,
        'current_cycle': current_cycle,
        'years': years,
        'selected_year': selected_year,
        'read_only': read_only,
    })


@login_required
def planejamento_objetivo_institucional_create(request, cycle_id):
    if not can_manage_institutional_objectives(request.user):
        messages.error(request, 'O grupo Administração possui apenas acesso de consulta aos objetivos institucionais.')
        return redirect('planejamento_objetivo_institucional_menu')
    cycle = get_object_or_404(Cycle, pk=cycle_id)
    if block_closed_cycle(request, cycle):
        return redirect('planejamento_ciclo_detail', cycle_id=cycle.id)
    if request.method == 'POST':
        description = request.POST.get('description', '').strip()
        if not description:
            messages.error(request, 'Descreva o objetivo institucional.')
            return redirect('planejamento_ciclo_detail', cycle_id=cycle.id)
        InstitutionalObjective.objects.create(cycle=cycle, description=description, status=request.POST.get('status', 'draft'))
        messages.success(request, 'Objetivo institucional criado.')
        return redirect('planejamento_ciclo_detail', cycle_id=cycle.id)
    return render(request, 'shared/planejamento_objetivo_form.html', {'cycle': cycle, 'kind': 'institucional', 'editing': False})


@login_required
def planejamento_objetivo_departamental_menu(request):
    department = user_department(request.user)
    institucionais = list(
        InstitutionalObjective.objects.select_related('cycle').order_by('-date_created')
    )
    for item in institucionais:
        item.available_department_percentage = available_department_percentage(item, department)
    institucionais_abertos = [
        item for item in institucionais
        if not item.cycle_locked or can_bypass_cycle_lock(request.user)
    ]
    institucional = next((
        item for item in institucionais_abertos
        if item.cycle.start_date <= timezone.localdate() <= item.cycle.end_date
    ), None) or (institucionais_abertos[0] if institucionais_abertos else None)
    if request.method == 'POST' and not can_manage_department_objectives(request.user):
        messages.error(request, 'Acesso apenas de consulta a estes objetivos.')
        return redirect('planejamento_objetivo_departamental_menu')
    if request.method == 'POST':
        description = request.POST.get('description', '').strip()
        institutional_objective_id = request.POST.get('institutional_objective')
        if not description or not institutional_objective_id or not request.POST.get('percentagem', '').strip():
            messages.error(request, 'Preencha todos os campos obrigatórios do objetivo departamental.')
            return redirect('planejamento_objetivo_departamental_menu')
        if not department:
            messages.error(request, 'Associe um departamento ao utilizador antes de criar o objetivo.')
            return redirect('planejamento_objetivo_departamental_menu')
        institucional = get_object_or_404(InstitutionalObjective, pk=institutional_objective_id)
        if block_closed_cycle(request, institucional.cycle):
            return redirect('planejamento_objetivo_departamental_menu')
        percentagem, percentage_error = individual_objective_percentage(request)
        if percentage_error:
            messages.error(request, percentage_error.replace('na tarefa', 'no objetivo departamental'))
            return redirect('planejamento_objetivo_departamental_menu')
        percentage_error = validate_available_department_percentage(institucional, percentagem, department)
        if percentage_error:
            messages.error(request, percentage_error)
            return redirect('planejamento_objetivo_departamental_menu')
        DepartmentObjective.objects.create(
            institutional_objective=institucional,
            department=department,
            description=description,
            percentagem=percentagem,
            status='active',
        )
        messages.success(request, 'Objetivo departamental criado.')
        return redirect('planejamento_objetivo_departamental_menu')
    objective_queryset = department_objectives_for_user(
        request.user,
        DepartmentObjective.objects.select_related(
            'institutional_objective__cycle', 'department', 'domain',
        ).prefetch_related('approval_history__domain').order_by('-date_created'),
    )
    can_filter_by_department = is_council(request.user) or is_administrator(request.user)
    department_options = []
    selected_department_id = None
    selected_department = None
    if can_filter_by_department:
        department_options = list(objective_queryset.filter(department_id__isnull=False)
            .values('department_id', 'department__name')
            .annotate(total=Count('pk'))
            .order_by('department__name', 'department_id'))
        requested_department = request.GET.get('department')
        selected_department = next((
            option for option in department_options
            if str(option['department_id']) == requested_department
        ), None)
    all_departments_total = None
    if selected_department is not None:
        selected_department_id = selected_department['department_id']
        all_departments_total = objective_queryset.count()
        objective_queryset = objective_queryset.filter(department_id=selected_department_id)
    objective_list = list(objective_queryset)
    if all_departments_total is None:
        all_departments_total = len(objective_list)
    department_completed_total = sum(
        objective.automatic_status == 'completed' for objective in objective_list
    )
    department_active_total = sum(
        objective.automatic_status != 'completed'
        and objective.approval_status == 'approved'
        for objective in objective_list
    )
    department_pending_approval_total = sum(
        objective.approval_status == 'pending_approval' for objective in objective_list
    )
    # A filtragem pertence à listagem e deve estar disponível para qualquer
    # perfil que tenha acesso a ela; o queryset já aplica o escopo por grupo.
    can_filter_department_objectives = True
    department_filter = request.GET.get('status', 'all')
    if department_filter not in {'all', 'active', 'pending_approval', 'completed'}:
        department_filter = 'all'
    if department_filter == 'active':
        objetivos = [
            objective for objective in objective_list
            if objective.automatic_status != 'completed'
            and objective.approval_status == 'approved'
        ]
    elif department_filter == 'pending_approval':
        objetivos = [
            objective for objective in objective_list
            if objective.approval_status == 'pending_approval'
        ]
    elif department_filter == 'completed':
        objetivos = [
            objective for objective in objective_list
            if objective.automatic_status == 'completed'
        ]
    else:
        objetivos = objective_list
    objetivos = paginate_records(request, objetivos, per_page=5)
    return render(request, 'shared/objetivo_departamental.html', {
        'objetivos': objetivos,
        'department_filter': department_filter,
        'all_departments_total': all_departments_total,
        'department_active_total': department_active_total,
        'department_pending_approval_total': department_pending_approval_total,
        'department_completed_total': department_completed_total,
        'can_filter_department_objectives': can_filter_department_objectives,
        'can_filter_by_department': can_filter_by_department,
        'department_options': department_options,
        'selected_department': selected_department,
        'selected_department_id': selected_department_id,
        'institucional': institucional,
        'institucionais': institucionais,
        'institucionais_abertos': institucionais_abertos,
        'read_only': not can_manage_department_objectives(request.user),
    })


@login_required
def planejamento_objetivo_institucional_edit(request, objetivo_id):
    if not can_manage_institutional_objectives(request.user):
        messages.error(request, 'O grupo Administração possui apenas acesso de consulta aos objetivos institucionais.')
        return redirect('planejamento_objetivo_institucional_menu')
    objetivo = get_object_or_404(InstitutionalObjective, pk=objetivo_id)
    if block_closed_cycle(request, objetivo.cycle):
        return redirect('planejamento_objetivo_institucional_menu')
    if objetivo.edit_deadline_passed and not can_bypass_cycle_lock(request.user):
        messages.error(request, 'A data limite foi ultrapassada. Este registo já não pode ser editado.')
        return redirect('planejamento_objetivo_institucional_menu')
    if not objetivo.domain_id or objetivo.domain.category != 'objective' or objetivo.domain.code == 'completed':
        messages.error(request, 'Apenas objetivos abertos podem ser editados.')
        return redirect('planejamento_objetivo_institucional_menu')
    if request.method == 'POST':
        objetivo.description = request.POST.get('description', objetivo.description).strip()
        objetivo.status = request.POST.get('status', objetivo.status)
        objetivo.save()
        messages.success(request, 'Objetivo institucional atualizado.')
        if request.POST.get('next') == 'objective_menu':
            return redirect('planejamento_objetivo_institucional_menu')
        return redirect('planejamento_ciclo_detail', cycle_id=objetivo.cycle_id)
    return render(request, 'shared/planejamento_objetivo_form.html', {'cycle': objetivo.cycle, 'objetivo': objetivo, 'kind': 'institucional', 'editing': True})


@login_required
def planejamento_objetivo_institucional_delete(request, objetivo_id):
    if not can_manage_institutional_objectives(request.user):
        messages.error(request, 'O grupo Administração possui apenas acesso de consulta aos objetivos institucionais.')
        return redirect('planejamento_objetivo_institucional_menu')
    objetivo = get_object_or_404(InstitutionalObjective, pk=objetivo_id)
    if block_closed_cycle(request, objetivo.cycle):
        return redirect('planejamento_objetivo_institucional_menu')
    if not objetivo.domain_id or objetivo.domain.category != 'objective' or objetivo.domain.code == 'completed':
        messages.error(request, 'Apenas objetivos abertos podem ser eliminados.')
        return redirect('planejamento_objetivo_institucional_menu')
    if request.method == 'POST':
        cycle_id = objetivo.cycle_id
        objetivo.delete()
        messages.success(request, 'Objetivo institucional removido.')
        if request.POST.get('next') == 'objective_menu':
            return redirect('planejamento_objetivo_institucional_menu')
        return redirect('planejamento_ciclo_detail', cycle_id=cycle_id)
    return redirect('planejamento_ciclo_detail', cycle_id=objetivo.cycle_id)


@login_required
def planejamento_objetivo_institucional_toggle_status(request, objetivo_id):
    if not can_manage_institutional_objectives(request.user):
        messages.error(request, 'O grupo Administração possui apenas acesso de consulta aos objetivos institucionais.')
        return redirect('planejamento_objetivo_institucional_menu')
    objetivo = get_object_or_404(
        InstitutionalObjective.objects.select_related('domain'), pk=objetivo_id
    )
    if block_closed_cycle(request, objetivo.cycle):
        return redirect('planejamento_objetivo_institucional_menu')
    if request.method != 'POST':
        return redirect('planejamento_objetivo_institucional_menu')

    target_type = request.POST.get('target_type')
    if target_type not in {'1', '2'}:
        messages.error(request, 'Selecione o novo estado do objetivo.')
        return redirect('planejamento_objetivo_institucional_menu')
    target_type = int(target_type)
    current_type = 1 if objetivo.is_open else 2
    if target_type == 2 and objetivo.edit_deadline_passed:
        messages.error(request, 'A data limite foi ultrapassada. Este objetivo já não pode ser concluído.')
        return redirect('planejamento_objetivo_institucional_menu')
    if target_type == current_type:
        messages.info(request, 'O objetivo já se encontra nesse estado.')
        return redirect('planejamento_objetivo_institucional_menu')

    objetivo.domain = get_domain('objective', 'completed' if target_type == 2 else 'active')
    objetivo.save(update_fields=['domain', 'date_update'])
    action = 'concluído' if target_type == 2 else 'reaberto'
    messages.success(request, f'Objetivo institucional {action} com sucesso.')
    return redirect('planejamento_objetivo_institucional_menu')


@department_objective_write_required
def planejamento_objetivo_departamental_create(request, objetivo_id):
    institucional = get_object_or_404(InstitutionalObjective, pk=objetivo_id)
    if block_closed_cycle(request, institucional.cycle):
        return redirect('planejamento_ciclo_detail', cycle_id=institucional.cycle_id)
    if request.method == 'POST':
        description = request.POST.get('description', '').strip()
        department = user_department(request.user)
        percentagem, percentage_error = individual_objective_percentage(request)
        if not description or not request.POST.get('percentagem', '').strip():
            messages.error(request, 'Preencha todos os campos obrigatórios do objetivo departamental.')
            return redirect('planejamento_ciclo_detail', cycle_id=institucional.cycle_id)
        if not department:
            messages.error(request, 'Associe um departamento ao utilizador antes de criar o objetivo.')
            return redirect('planejamento_ciclo_detail', cycle_id=institucional.cycle_id)
        if percentage_error:
            messages.error(request, percentage_error.replace('na tarefa', 'no objetivo departamental'))
            return redirect('planejamento_ciclo_detail', cycle_id=institucional.cycle_id)
        percentage_error = validate_available_department_percentage(institucional, percentagem, department)
        if percentage_error:
            messages.error(request, percentage_error)
            return redirect('planejamento_ciclo_detail', cycle_id=institucional.cycle_id)
        DepartmentObjective.objects.create(
            institutional_objective=institucional,
            department=department,
            description=description,
            percentagem=percentagem,
            status=request.POST.get('status', 'draft'),
        )
        messages.success(request, 'Objetivo departamental criado.')
        return redirect('planejamento_ciclo_detail', cycle_id=institucional.cycle_id)
    return render(request, 'shared/planejamento_objetivo_form.html', {'cycle': institucional.cycle, 'kind': 'departamental', 'parent': institucional, 'available_percentage': available_department_percentage(institucional, user_department(request.user)), 'editing': False})


@department_objective_write_required
def planejamento_objetivo_departamental_edit(request, objetivo_id):
    objetivo = get_object_or_404(
        department_objectives_for_user(request.user).select_related('domain').prefetch_related(
            'approval_history__domain'
        ),
        pk=objetivo_id,
    )
    if block_closed_cycle(request, objetivo.institutional_objective.cycle):
        return redirect('planejamento_objetivo_departamental_menu')
    if objetivo.edit_deadline_passed and not can_bypass_cycle_lock(request.user):
        messages.error(request, 'A data limite foi ultrapassada. Este registo já não pode ser editado.')
        return redirect('planejamento_objetivo_departamental_menu')
    if not objetivo.can_be_edited and not can_bypass_cycle_lock(request.user):
        messages.error(request, 'Apenas objetivos em andamento ou rejeitados podem ser editados.')
        return redirect('planejamento_objetivo_departamental_menu')
    if request.method == 'POST':
        was_rejected = objetivo.approval_status == 'rejected'
        description = request.POST.get('description', '').strip()
        institutional_objective_id = request.POST.get('institutional_objective')
        if not description or not institutional_objective_id or not request.POST.get('percentagem', '').strip():
            messages.error(request, 'Preencha todos os campos obrigatórios do objetivo departamental.')
            return redirect('planejamento_objetivo_departamental_menu')
        objetivo.description = description
        if institutional_objective_id:
            objetivo.institutional_objective = get_object_or_404(InstitutionalObjective, pk=institutional_objective_id)
        percentagem, percentage_error = individual_objective_percentage(request)
        if percentage_error:
            messages.error(request, percentage_error.replace('na tarefa', 'no objetivo departamental'))
            return redirect('planejamento_objetivo_departamental_menu')
        percentage_error = validate_available_department_percentage(
            objetivo.institutional_objective, percentagem, objetivo.department, exclude_objective_id=objetivo.id,
        )
        if percentage_error:
            messages.error(request, percentage_error)
            return redirect('planejamento_objetivo_departamental_menu')
        objetivo.percentagem = percentagem
        objetivo.status = request.POST.get('status', objetivo.status)
        objetivo.save()
        if was_rejected:
            AprovacaoTarefa.objects.create(
                department_objective=objetivo,
                domain=None,
                obs='',
            )
            messages.success(request, 'Objetivo atualizado e reenviado para aprovação.')
        else:
            messages.success(request, 'Objetivo departamental atualizado.')
        if request.POST.get('next') == 'department_menu':
            return redirect('planejamento_objetivo_departamental_menu')
        return redirect('planejamento_ciclo_detail', cycle_id=objetivo.institutional_objective.cycle_id)
    return render(request, 'shared/planejamento_objetivo_form.html', {'cycle': objetivo.institutional_objective.cycle, 'objetivo': objetivo, 'kind': 'departamental', 'parent': objetivo.institutional_objective, 'available_percentage': available_department_percentage(objetivo.institutional_objective, objetivo.department, exclude_objective_id=objetivo.id), 'editing': True})


@department_objective_write_required
def planejamento_objetivo_departamental_delete(request, objetivo_id):
    objetivo = get_object_or_404(
        department_objectives_for_user(request.user), pk=objetivo_id
    )
    if block_closed_cycle(request, objetivo.institutional_objective.cycle):
        return redirect('planejamento_objetivo_departamental_menu')
    if not objetivo.domain_id or objetivo.domain.category != 'objective' or objetivo.domain.code == 'completed':
        messages.error(request, 'Apenas objetivos abertos podem ser eliminados.')
        return redirect('planejamento_objetivo_departamental_menu')
    if request.method == 'POST':
        cycle_id = objetivo.institutional_objective.cycle_id
        objetivo.delete()
        messages.success(request, 'Objetivo departamental removido.')
        if request.POST.get('next') == 'department_menu':
            return redirect('planejamento_objetivo_departamental_menu')
        return redirect('planejamento_ciclo_detail', cycle_id=cycle_id)
    return redirect('planejamento_ciclo_detail', cycle_id=objetivo.institutional_objective.cycle_id)


@department_objective_write_required
def planejamento_objetivo_departamental_toggle_status(request, objetivo_id):
    objetivo = get_object_or_404(
        department_objectives_for_user(
            request.user,
            DepartmentObjective.objects.select_related('domain'),
        ),
        pk=objetivo_id,
    )
    if block_closed_cycle(request, objetivo.institutional_objective.cycle):
        return redirect('planejamento_objetivo_departamental_menu')
    if request.method != 'POST':
        return redirect('planejamento_objetivo_departamental_menu')

    target_type = request.POST.get('target_type')
    if target_type not in {'1', '2'}:
        messages.error(request, 'Selecione o novo estado do objetivo.')
        return redirect('planejamento_objetivo_departamental_menu')
    target_type = int(target_type)
    if target_type == 2 and not objetivo.is_approved:
        messages.error(request, 'O objetivo precisa ser aprovado antes de ser concluído.')
        return redirect('planejamento_objetivo_departamental_menu')
    if target_type == 2 and objetivo.edit_deadline_passed:
        messages.error(request, 'A data limite foi ultrapassada. Este objetivo já não pode ser concluído.')
        return redirect('planejamento_objetivo_departamental_menu')
    current_type = 1 if objetivo.is_open else 2
    if target_type == current_type:
        messages.info(request, 'O objetivo já se encontra nesse estado.')
        return redirect('planejamento_objetivo_departamental_menu')

    objetivo.domain = get_domain('objective', 'completed' if target_type == 2 else 'active')
    objetivo.save(update_fields=['domain', 'date_update'])
    action = 'concluído' if target_type == 2 else 'reaberto'
    messages.success(request, f'Objetivo departamental {action} com sucesso.')
    return redirect('planejamento_objetivo_departamental_menu')


@login_required
def planejamento_objetivo_departamental_aprovacao(request, objetivo_id):
    if not is_council(request.user):
        messages.error(request, 'Apenas o Conselho de Administração pode aprovar tarefas departamentais.')
        return redirect('planejamento_objetivo_departamental_menu')
    if request.method != 'POST':
        return redirect('planejamento_objetivo_departamental_menu')

    objetivo = get_object_or_404(
        DepartmentObjective.objects.prefetch_related('approval_history__domain'),
        pk=objetivo_id,
    )
    if block_closed_cycle(request, objetivo.institutional_objective.cycle):
        return redirect('planejamento_objetivo_departamental_menu')
    decision = request.POST.get('decision')
    if decision not in {'approve', 'reject'}:
        messages.error(request, 'Selecione Aprovar ou Rejeitar.')
        return redirect('planejamento_objetivo_departamental_menu')

    approval_status = objetivo.approval_status
    can_decide = (
        approval_status == 'pending_approval'
        or (approval_status == 'rejected' and decision == 'approve')
    )
    if not can_decide:
        messages.error(
            request,
            'Só é possível decidir objetivos por aprovar ou aprovar um objetivo rejeitado.',
        )
        return redirect('planejamento_objetivo_departamental_menu')

    approved = decision == 'approve'
    approval_domain = get_domain('department_approval', 'approved' if approved else 'rejected')

    obs = request.POST.get('obs', '').strip()
    if not approved and not obs:
        messages.error(request, 'Indique o motivo da rejeição.')
        return redirect('planejamento_objetivo_departamental_menu')

    AprovacaoTarefa.objects.create(
        department_objective=objetivo,
        domain=approval_domain,
        obs=obs,
    )

    messages.success(
        request,
        'Objetivo departamental aprovado.' if approved else 'Objetivo departamental rejeitado.',
    )
    return redirect('planejamento_objetivo_departamental_menu')


@objective_write_required
def planejamento_objetivo_individual_create(request, objetivo_id):
    departamental = get_object_or_404(
        department_objectives_for_user(
            request.user,
            DepartmentObjective.objects.prefetch_related('approval_history__domain'),
        ),
        pk=objetivo_id,
    )
    if block_closed_cycle(request, departamental.institutional_objective.cycle):
        return redirect('planejamento_objetivo_individual_menu')
    if not departamental.is_approved:
        messages.error(
            request,
            'O objetivo departamental precisa ser aprovado antes de receber tarefas individuais.',
        )
        return redirect('planejamento_objetivo_individual_menu')
    if request.method == 'POST':
        description = request.POST.get('description', '').strip()
        if not description:
            messages.error(request, 'Descreva o objetivo individual.')
            return redirect('planejamento_ciclo_detail', cycle_id=departamental.institutional_objective.cycle_id)
        start_date, end_date, date_error = individual_objective_dates(request)
        if date_error:
            messages.error(request, date_error)
            return redirect('planejamento_ciclo_detail', cycle_id=departamental.institutional_objective.cycle_id)
        date_error = validate_individual_dates_within_cycle(
            start_date, end_date, departamental.institutional_objective.cycle,
        )
        if date_error:
            messages.error(request, date_error)
            return redirect('planejamento_ciclo_detail', cycle_id=departamental.institutional_objective.cycle_id)
        percentagem, percentage_error = individual_objective_percentage(request)
        if percentage_error:
            messages.error(request, percentage_error)
            return redirect('planejamento_ciclo_detail', cycle_id=departamental.institutional_objective.cycle_id)
        percentage_error = validate_available_individual_percentage(
            departamental,
            percentagem,
            request.user,
        )
        if percentage_error:
            messages.error(request, percentage_error)
            return redirect('planejamento_ciclo_detail', cycle_id=departamental.institutional_objective.cycle_id)
        user_id = request.POST.get('user')
        if not user_id:
            messages.error(request, 'Selecione o utilizador.')
            return redirect('planejamento_ciclo_detail', cycle_id=departamental.institutional_objective.cycle_id)
        user = get_object_or_404(get_user_model(), pk=user_id, is_active=True)
        department = objective_department_for_request(request, departamental)
        if not can_receive_individual_objective(request.user, user) or not department or user_department(user) != department:
            messages.error(request, 'Selecione um responsável autorizado do mesmo departamento do objetivo.')
            return redirect('planejamento_ciclo_detail', cycle_id=departamental.institutional_objective.cycle_id)
        IndividualObjective.objects.create(
            department_objective=departamental,
            user=user,
            description=description,
            start_date=start_date,
            end_date=end_date,
            percentagem=percentagem,
            status=request.POST.get('status', 'draft'),
        )
        messages.success(request, 'Objetivo individual criado.')
        return redirect('planejamento_ciclo_detail', cycle_id=departamental.institutional_objective.cycle_id)
    users = individual_assignees_for_user(request.user)
    cycle = departamental.institutional_objective.cycle
    return render(request, 'shared/planejamento_objetivo_form.html', {'cycle': cycle, 'kind': 'individual', 'parent': departamental, 'users': users, 'available_percentage': available_individual_percentage(departamental, request.user), 'individual_min_date': cycle.start_date + timedelta(days=1), 'individual_max_date': cycle.end_date - timedelta(days=1), 'assignee_label': 'Gestor' if is_council(request.user) else 'Utilizador', 'editing': False})


@login_required
def planejamento_objetivo_individual_menu(request):
    departamentos_queryset = approved_department_objectives_for_user(
        request.user,
        DepartmentObjective.objects.select_related(
            'institutional_objective__cycle', 'department',
        ).prefetch_related('approval_history__domain').order_by('-date_created'),
    )
    users = individual_assignees_for_user(request.user)
    departamentos = list(departamentos_queryset)
    if is_council(request.user):
        departamentos_opcoes = list(
            DepartmentObjective.objects.select_related(
                'institutional_objective__cycle', 'department',
            ).prefetch_related('approval_history__domain').order_by(
                'department__name', '-date_created',
            )
        )
    else:
        departamentos_opcoes = departamentos
    for department_objective in departamentos_opcoes:
        department_objective.available_percentage = available_individual_percentage(
            department_objective,
            request.user,
        )
        cycle = department_objective.institutional_objective.cycle
        department_objective.task_start_min = cycle.start_date + timedelta(days=1)
        department_objective.task_end_max = cycle.end_date - timedelta(days=1)
    if is_council(request.user):
        for department_objective in departamentos:
            department_objective.available_percentage = available_individual_percentage(
                department_objective, request.user,
            )
            cycle = department_objective.institutional_objective.cycle
            department_objective.task_start_min = cycle.start_date + timedelta(days=1)
            department_objective.task_end_max = cycle.end_date - timedelta(days=1)
    departamentos_abertos = [
        item for item in departamentos
        if not item.cycle_locked or can_bypass_cycle_lock(request.user)
    ]
    departamento_ativo = next((item for item in departamentos_abertos if item.automatic_status == 'active'), None)
    if request.method == 'POST' and not can_manage_operational_objectives(request.user):
        messages.error(request, 'Acesso apenas de consulta a estes objetivos.')
        return redirect('planejamento_objetivo_individual_menu')
    if request.method == 'POST':
        description = request.POST.get('description', '').strip()
        department_id = request.POST.get('department_objective')
        user_id = request.POST.get('user')
        if not description:
            messages.error(request, 'Descreva o objetivo individual.')
            return redirect('planejamento_objetivo_individual_menu')
        start_date, end_date, date_error = individual_objective_dates(request)
        if date_error:
            messages.error(request, date_error)
            return redirect('planejamento_objetivo_individual_menu')
        percentagem, percentage_error = individual_objective_percentage(request)
        if percentage_error:
            messages.error(request, percentage_error)
            return redirect('planejamento_objetivo_individual_menu')
        if not department_id or not user_id:
            messages.error(request, 'Selecione o objetivo departamental e o utilizador.')
            return redirect('planejamento_objetivo_individual_menu')
        department = get_object_or_404(departamentos_queryset, pk=department_id)
        if block_closed_cycle(request, department.institutional_objective.cycle):
            return redirect('planejamento_objetivo_individual_menu')
        if not department.is_approved:
            messages.error(request, 'Selecione um objetivo departamental aprovado.')
            return redirect('planejamento_objetivo_individual_menu')
        date_error = validate_individual_dates_within_cycle(
            start_date, end_date, department.institutional_objective.cycle,
        )
        if date_error:
            messages.error(request, date_error)
            return redirect('planejamento_objetivo_individual_menu')
        percentage_error = validate_available_individual_percentage(
            department,
            percentagem,
            request.user,
        )
        if percentage_error:
            messages.error(request, percentage_error)
            return redirect('planejamento_objetivo_individual_menu')
        user = get_object_or_404(users, pk=user_id)
        objective_department = objective_department_for_request(request, department)
        if not can_receive_individual_objective(request.user, user) or not objective_department or user_department(user) != objective_department:
            messages.error(request, 'Selecione um responsável autorizado do mesmo departamento do objetivo.')
            return redirect('planejamento_objetivo_individual_menu')
        IndividualObjective.objects.create(
            department_objective=department,
            user=user,
            description=description,
            start_date=start_date,
            end_date=end_date,
            percentagem=percentagem,
            status='active',
        )
        messages.success(request, 'Objetivo individual criado.')
        return redirect('planejamento_objetivo_individual_menu')
    can_browse_all_objectives = is_council(request.user) or is_administrator(request.user)
    objective_queryset = IndividualObjective.objects.select_related(
        'department_objective__institutional_objective__cycle',
        'department_objective__department',
        'user',
    ).prefetch_related('occurrence_records').order_by('-date_created', '-pk')
    department_options = []
    selected_department = None
    selected_department_id = None
    if can_browse_all_objectives:
        department_options = list(objective_queryset.filter(department_objective__department__isnull=False)
            .values(
                department_id=F('department_objective__department_id'),
                department__name=F('department_objective__department__name'),
            ).annotate(total=Count('pk')).order_by('department__name', 'department_id'))
        requested_department = request.GET.get('department')
        selected_department = next((
            option for option in department_options
            if str(option['department_id']) == requested_department
        ), None)
        if selected_department is not None:
            selected_department_id = selected_department['department_id']
        writable_scope = individual_objectives_for_user(
            request.user, IndividualObjective.objects.filter(pk=OuterRef('pk')),
        )
        objective_queryset = objective_queryset.annotate(in_individual_write_scope=Exists(writable_scope))
    else:
        objective_queryset = individual_objectives_for_user(request.user, objective_queryset)

    all_departments_total = None
    if selected_department_id is not None:
        all_departments_total = objective_queryset.count()
        objective_queryset = objective_queryset.filter(department_objective__department_id=selected_department_id)
    collaborator_options = []
    selected_collaborator = None
    show_status_filters = not can_browse_all_objectives and is_manager(request.user)
    if can_browse_all_objectives or show_status_filters:
        collaborator_options = list(objective_queryset.values(
            'user_id', 'user__first_name', 'user__last_name', 'user__username',
        ).annotate(total=Count('pk')).order_by('user__first_name', 'user__last_name', 'user__username', 'user_id'))
        for option in collaborator_options:
            option['name'] = f"{option['user__first_name']} {option['user__last_name']}".strip() or option['user__username']
        requested_collaborator = request.GET.get('collaborator')
        selected_collaborator = next((
            option for option in collaborator_options if str(option['user_id']) == requested_collaborator
        ), None)
        if selected_collaborator is not None:
            if can_browse_all_objectives and all_departments_total is None:
                all_departments_total = sum(option['total'] for option in collaborator_options)
            objective_queryset = objective_queryset.filter(user_id=selected_collaborator['user_id'])
    individual_filter = request.GET.get('status', 'all') if show_status_filters else 'all'
    if individual_filter not in {'all', 'active', 'completed'}:
        individual_filter = 'all'
    objetivos = objective_queryset
    individual_total = individual_active_total = individual_completed_total = 0
    if show_status_filters:
        objective_list = list(objective_queryset)
        individual_total = len(objective_list)
        individual_completed_total = sum(
            objective.automatic_status == 'completed' for objective in objective_list
        )
        individual_active_total = individual_total - individual_completed_total
        objetivos = objective_list
        if individual_filter != 'all':
            objetivos = [
                objective for objective in objective_list
                if (objective.automatic_status == 'completed') == (individual_filter == 'completed')
            ]
    objetivos = paginate_records(request, objetivos, per_page=5 if can_browse_all_objectives else 10)
    if can_browse_all_objectives and all_departments_total is None:
        all_departments_total = objetivos.paginator.count
    return render(request, 'shared/objetivo_individual.html', {
        'objetivos': objetivos,
        'can_browse_all_objectives': can_browse_all_objectives,
        'show_status_filters': show_status_filters,
        'collaborator_options': collaborator_options,
        'selected_collaborator': selected_collaborator,
        'all_departments_total': all_departments_total,
        'department_options': department_options,
        'selected_department': selected_department,
        'selected_department_id': selected_department_id,
        'individual_filter': individual_filter,
        'individual_total': individual_total,
        'individual_active_total': individual_active_total,
        'individual_completed_total': individual_completed_total,
        'departamentos': departamentos,
        'departamentos_opcoes': departamentos_opcoes,
        'departamentos_abertos': departamentos_abertos,
        'users': users,
        'assignee_label': 'Gestor' if is_council(request.user) else 'Responsável',
        'departamento_ativo': departamento_ativo,
        'read_only': not can_manage_operational_objectives(request.user),
    })


@objective_write_required
def planejamento_objetivo_individual_edit(request, objetivo_id):
    objetivo = get_object_or_404(
        individual_objectives_for_user(request.user), pk=objetivo_id
    )
    if block_closed_cycle(request, objetivo.department_objective.institutional_objective.cycle):
        return redirect('planejamento_objetivo_individual_menu')
    if objetivo.edit_deadline_passed and not can_bypass_cycle_lock(request.user):
        messages.error(request, 'A data limite foi ultrapassada. Este registo já não pode ser editado.')
        return redirect('planejamento_objetivo_individual_menu')
    if objetivo.automatic_status == 'completed' and not can_bypass_cycle_lock(request.user):
        messages.error(request, 'Uma tarefa individual concluída não pode ser editada.')
        return redirect('planejamento_objetivo_individual_menu')
    if request.method == 'POST':
        objetivo.description = request.POST.get('description', objetivo.description).strip()
        start_date, end_date, date_error = individual_objective_dates(request)
        if date_error:
            messages.error(request, date_error)
            if request.POST.get('next') == 'individual_menu':
                return redirect('planejamento_objetivo_individual_menu')
            return redirect('planejamento_ciclo_detail', cycle_id=objetivo.department_objective.institutional_objective.cycle_id)
        objetivo.start_date = start_date
        objetivo.end_date = end_date
        percentagem, percentage_error = individual_objective_percentage(request)
        if percentage_error:
            messages.error(request, percentage_error)
            if request.POST.get('next') == 'individual_menu':
                return redirect('planejamento_objetivo_individual_menu')
            return redirect('planejamento_ciclo_detail', cycle_id=objetivo.department_objective.institutional_objective.cycle_id)
        department_id = request.POST.get('department_objective')
        selected_department = objetivo.department_objective
        if department_id:
            selected_department = get_object_or_404(
                approved_department_objectives_for_user(request.user),
                pk=department_id,
            )
        date_error = validate_individual_dates_within_cycle(
            start_date, end_date, selected_department.institutional_objective.cycle,
        )
        if date_error:
            messages.error(request, date_error)
            if request.POST.get('next') == 'individual_menu':
                return redirect('planejamento_objetivo_individual_menu')
            return redirect('planejamento_ciclo_detail', cycle_id=objetivo.department_objective.institutional_objective.cycle_id)
        percentage_error = validate_available_individual_percentage(
            selected_department,
            percentagem,
            request.user,
            exclude_objective_id=objetivo.id,
        )
        if percentage_error:
            messages.error(request, percentage_error)
            if request.POST.get('next') == 'individual_menu':
                return redirect('planejamento_objetivo_individual_menu')
            return redirect('planejamento_ciclo_detail', cycle_id=objetivo.department_objective.institutional_objective.cycle_id)
        objetivo.percentagem = percentagem
        objetivo.department_objective = selected_department
        if request.POST.get('user'):
            user = get_object_or_404(
                individual_assignees_for_user(request.user), pk=request.POST.get('user')
            )
            objective_department = objective_department_for_request(request, objetivo.department_objective)
            if not can_receive_individual_objective(request.user, user) or not objective_department or user_department(user) != objective_department:
                messages.error(request, 'Selecione um responsável autorizado do mesmo departamento do objetivo.')
                return redirect('planejamento_objetivo_individual_menu')
            objetivo.user = user
        objetivo.save()
        messages.success(request, 'Objetivo individual atualizado.')
        if request.POST.get('next') == 'individual_menu':
            return redirect('planejamento_objetivo_individual_menu')
        return redirect('planejamento_ciclo_detail', cycle_id=objetivo.department_objective.institutional_objective.cycle_id)
    users = individual_assignees_for_user(request.user)
    cycle = objetivo.department_objective.institutional_objective.cycle
    return render(request, 'shared/planejamento_objetivo_form.html', {'cycle': cycle, 'objetivo': objetivo, 'kind': 'individual', 'parent': objetivo.department_objective, 'users': users, 'available_percentage': available_individual_percentage(objetivo.department_objective, request.user, exclude_objective_id=objetivo.id), 'individual_min_date': cycle.start_date + timedelta(days=1), 'individual_max_date': cycle.end_date - timedelta(days=1), 'assignee_label': 'Gestor' if is_council(request.user) else 'Utilizador', 'editing': True})


@objective_write_required
def planejamento_objetivo_individual_delete(request, objetivo_id):
    objetivo = get_object_or_404(
        individual_objectives_for_user(request.user), pk=objetivo_id
    )
    if block_closed_cycle(request, objetivo.department_objective.institutional_objective.cycle):
        return redirect('planejamento_objetivo_individual_menu')
    if request.method == 'POST':
        cycle_id = objetivo.department_objective.institutional_objective.cycle_id
        objetivo.delete()
        messages.success(request, 'Objetivo individual removido.')
        if request.POST.get('next') == 'individual_menu':
            return redirect('planejamento_objetivo_individual_menu')
        return redirect('planejamento_ciclo_detail', cycle_id=cycle_id)
    return redirect('planejamento_ciclo_detail', cycle_id=objetivo.department_objective.institutional_objective.cycle_id)


@login_required
def colaborador_tarefa_atualizar(request, objetivo_id):
    if not is_collaborator(request.user):
        messages.error(request, 'Apenas colaboradores podem atualizar as tarefas atribuídas.')
        return redirect('menu_home')
    if request.method != 'POST':
        return redirect('menu_home')

    department = user_department(request.user)
    tasks = IndividualObjective.objects.select_related(
        'department_objective__institutional_objective__cycle',
        'department_objective__department',
    ).filter(user=request.user)
    if department:
        tasks = tasks.filter(department_objective__department=department)
    else:
        tasks = tasks.none()
    task = get_object_or_404(tasks, pk=objetivo_id)

    if task.department_objective.institutional_objective.cycle.automatic_status == 'closed':
        messages.error(request, 'Não é possível atualizar uma tarefa de um ciclo encerrado.')
        return redirect('menu_home')

    action = request.POST.get('action')
    if action == 'complete' and task.status != 'completed' and not task.can_complete:
        messages.error(request, 'A data limite foi ultrapassada. Esta tarefa já não pode ser concluída.')
        return redirect('menu_home')
    if action == 'start' and task.status == 'draft':
        task.status = 'active'
        task.save(update_fields=['domain', 'date_update'])
        messages.success(request, 'Tarefa iniciada com sucesso.')
    elif action == 'complete' and task.status != 'completed':
        task.status = 'completed'
        task.save(update_fields=['domain', 'date_update'])
        messages.success(request, 'Tarefa concluída com sucesso.')
    else:
        messages.error(request, 'A tarefa já foi atualizada ou a ação não é válida.')
    return redirect('menu_home')


@login_required
def colaborador_ocorrencia_criar(request, objetivo_id):
    if not is_collaborator(request.user):
        messages.error(request, 'Apenas colaboradores podem registar ocorrências nas suas tarefas.')
        return redirect('menu_home')
    if request.method != 'POST':
        return redirect('menu_home')

    department = user_department(request.user)
    tasks = IndividualObjective.objects.select_related(
        'department_objective__institutional_objective__cycle',
        'department_objective__department',
    ).filter(user=request.user)
    if department:
        tasks = tasks.filter(department_objective__department=department)
    else:
        tasks = tasks.none()
    task = get_object_or_404(tasks, pk=objetivo_id)

    if not task.can_register_occurrence:
        messages.error(
            request,
            'Só é possível registar ocorrências em tarefas em andamento e dentro do prazo definido.',
        )
        return redirect(f'{reverse("menu_home")}?status=active')

    description = request.POST.get('description', '').strip()
    if not description:
        messages.error(request, 'Descreva a ocorrência antes de guardar.')
    elif len(description) > 200:
        messages.error(request, 'A ocorrência não pode ultrapassar 200 caracteres.')
    else:
        RegistoOcorrencia.objects.create(
            individual_objective=task,
            description=description,
        )
        messages.success(request, 'Ocorrência registada com sucesso.')
    return redirect(f'{reverse("menu_home")}?status=active')


@login_required
def gestor_minhas_tarefas(request):
    if not is_manager(request.user):
        messages.error(request, 'Esta área está disponível apenas para o grupo Gestor.')
        return redirect('menu_home')

    department = user_department(request.user)
    tasks = IndividualObjective.objects.select_related(
        'department_objective__institutional_objective__cycle',
        'department_objective__department',
    ).prefetch_related('occurrence_records').filter(user=request.user)
    if department:
        tasks = tasks.filter(department_objective__department=department)
    else:
        tasks = tasks.none()
    task_list = list(tasks.order_by('end_date', '-date_created'))
    active_tasks = [task for task in task_list if task.automatic_status != 'completed']
    completed_tasks = [task for task in task_list if task.automatic_status == 'completed']
    task_filter = request.GET.get('status', 'all')
    if task_filter not in {'all', 'active', 'completed'}:
        task_filter = 'all'
    if task_filter == 'active':
        filtered_tasks = active_tasks
    elif task_filter == 'completed':
        filtered_tasks = completed_tasks
    else:
        filtered_tasks = task_list
    filtered_tasks = paginate_records(request, filtered_tasks)
    return render(request, 'gestor/tarefas.html', {
        'tasks': filtered_tasks,
        'task_filter': task_filter,
        'task_total': len(task_list),
        'active_total': len(active_tasks),
        'completed_total': len(completed_tasks),
        'manager_department': department,
    })


@login_required
def gestor_ocorrencia_criar(request, objetivo_id):
    if not is_manager(request.user):
        messages.error(request, 'Apenas o Gestor responsável pode registar ocorrências nesta tarefa.')
        return redirect('menu_home')
    if request.method != 'POST':
        return redirect('gestor_minhas_tarefas')

    department = user_department(request.user)
    tasks = IndividualObjective.objects.select_related(
        'department_objective__institutional_objective__cycle',
        'department_objective__department',
    ).filter(user=request.user)
    if department:
        tasks = tasks.filter(department_objective__department=department)
    else:
        tasks = tasks.none()
    task = get_object_or_404(tasks, pk=objetivo_id)

    if not task.can_register_occurrence:
        messages.error(
            request,
            'Só é possível registar ocorrências em tarefas em andamento e dentro do prazo definido.',
        )
        return redirect(f'{reverse("gestor_minhas_tarefas")}?status=active')

    description = request.POST.get('description', '').strip()
    if not description:
        messages.error(request, 'Descreva a ocorrência antes de guardar.')
    elif len(description) > 200:
        messages.error(request, 'A ocorrência não pode ultrapassar 200 caracteres.')
    else:
        RegistoOcorrencia.objects.create(
            individual_objective=task,
            description=description,
        )
        messages.success(request, 'Ocorrência registada com sucesso.')
    return redirect(f'{reverse("gestor_minhas_tarefas")}?status=active')


@login_required
def gestor_tarefa_concluir(request, objetivo_id):
    if not is_manager(request.user):
        messages.error(request, 'Apenas o Gestor responsável pode concluir esta tarefa.')
        return redirect('menu_home')
    if request.method != 'POST':
        return redirect('gestor_minhas_tarefas')

    department = user_department(request.user)
    tasks = IndividualObjective.objects.select_related(
        'department_objective__institutional_objective__cycle',
        'department_objective__department',
    ).filter(user=request.user)
    if department:
        tasks = tasks.filter(department_objective__department=department)
    else:
        tasks = tasks.none()
    task = get_object_or_404(tasks, pk=objetivo_id)

    if task.department_objective.institutional_objective.cycle.automatic_status == 'closed':
        messages.error(request, 'Não é possível concluir uma tarefa de um ciclo encerrado.')
    elif task.status != 'completed' and not task.can_complete:
        messages.error(request, 'A data limite foi ultrapassada. Esta tarefa já não pode ser concluída.')
    elif task.status == 'completed':
        messages.error(request, 'Esta tarefa já se encontra concluída.')
    else:
        task.status = 'completed'
        task.save(update_fields=['domain', 'date_update'])
        messages.success(request, 'Tarefa concluída com sucesso.')
    return redirect(f'{reverse("gestor_minhas_tarefas")}?status=active')


@planning_required
def cycle_create(request):
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        year = request.POST.get('year', '').strip()
        start_date = request.POST.get('start_date', '').strip()
        end_date = request.POST.get('end_date', '').strip()
        errors = []
        if not name:
            errors.append('Informe o nome do ciclo.')
        if not year.isdigit() or not 2000 <= int(year) <= 2100:
            errors.append('Informe um ano válido entre 2000 e 2100.')
        if not start_date or not end_date:
            errors.append('Informe as datas de início e fim.')
        if start_date and end_date and start_date > end_date:
            errors.append('A data de fim deve ser posterior ao início.')
        if errors:
            for error in errors:
                messages.error(request, error)
        else:
            cycle = Cycle.objects.create(
                name=name,
                year=int(year),
                start_date=start_date,
                end_date=end_date,
                status=request.POST.get('status', 'planned'),
            )
            messages.success(request, f'Ciclo {cycle} criado com sucesso.')
            if is_council(request.user):
                return redirect('planejamento_ciclo_detail', cycle_id=cycle.id)
            return redirect('cycle_detail', cycle_id=cycle.id)
    template_name = 'administracao/cycle_create.html' if is_council(request.user) else 'shared/cycle_create.html'
    return render(request, template_name)


@planning_required
def cycle_edit(request, cycle_id):
    cycle = get_object_or_404(Cycle, pk=cycle_id)
    if block_closed_cycle(request, cycle):
        return redirect('cycle_detail', cycle_id=cycle.id)
    if request.method == 'POST':
        cycle.name = request.POST.get('name', '').strip()
        cycle.year = request.POST.get('year', cycle.year)
        cycle.start_date = request.POST.get('start_date', cycle.start_date)
        cycle.end_date = request.POST.get('end_date', cycle.end_date)
        cycle.status = request.POST.get('status', cycle.status)
        cycle.save()
        messages.success(request, f'Ciclo {cycle} atualizado com sucesso.')
        return redirect('cycle_detail', cycle_id=cycle.id)
    return render(request, 'shared/cycle_form.html', {'cycle': cycle, 'editing': True})


@planning_required
def cycle_delete(request, cycle_id):
    cycle = get_object_or_404(Cycle, pk=cycle_id)
    if block_closed_cycle(request, cycle):
        return redirect('cycle_detail', cycle_id=cycle.id)
    if request.method == 'POST':
        cycle.delete()
        messages.success(request, 'Ciclo removido com sucesso.')
        return redirect('menu_home')
    return render(request, 'shared/confirm_delete.html', {'object': cycle, 'object_type': 'ciclo', 'cancel_url': 'cycle_detail', 'cancel_id': cycle.id})


@login_required
def cycle_detail(request, cycle_id):
    cycle = get_object_or_404(Cycle, pk=cycle_id)
    evaluations = cycle.evaluations.select_related('employee', 'evaluator')
    if not is_management(request.user):
        evaluations = evaluations.filter(employee=request.user)
    objectives = cycle.objectives.select_related('employee', 'created_by')
    follow_ups = cycle.follow_ups.select_related('employee', 'author')
    validations = cycle.validations.select_related('evaluation', 'validator')
    if not is_management(request.user):
        objectives = objectives.filter(employee=request.user)
        follow_ups = follow_ups.filter(employee=request.user)
    return render(request, 'shared/cycle_detail.html', {'cycle': cycle, 'evaluations': evaluations, 'objectives': objectives, 'follow_ups': follow_ups, 'validations': validations, 'phases': PHASES, 'can_manage': is_management(request.user), 'can_plan': can_plan(request.user), 'can_interact_with_cycle': cycle.automatic_status != 'closed' or can_bypass_cycle_lock(request.user)})


@planning_required
def objective_create(request, cycle_id):
    cycle = get_object_or_404(Cycle, pk=cycle_id)
    if block_closed_cycle(request, cycle):
        return redirect('cycle_detail', cycle_id=cycle.id)
    users = get_user_model().objects.filter(is_active=True).order_by('first_name', 'username')
    if request.method == 'POST':
        category = request.POST.get('category', 'individual')
        if is_council(request.user):
            category = 'organizational'
        Objective.objects.create(cycle=cycle, created_by=request.user, employee_id=None if category == 'organizational' else request.POST.get('employee') or None, category=category, title=request.POST.get('title', '').strip(), description=request.POST.get('description', '').strip(), measure=request.POST.get('measure', '').strip(), status=request.POST.get('status', 'draft'))
        messages.success(request, 'Objetivo registrado no planejamento.')
        return redirect('cycle_detail', cycle_id=cycle.id)
    template_name = 'administracao/objective_form.html' if is_council(request.user) else 'shared/objective_form.html'
    return render(request, template_name, {'cycle': cycle, 'users': users, 'is_council': is_council(request.user)})


@login_required
def follow_up_create(request, cycle_id):
    cycle = get_object_or_404(Cycle, pk=cycle_id)
    if block_closed_cycle(request, cycle):
        return redirect('cycle_detail', cycle_id=cycle.id)
    if request.method == 'POST':
        employee_id = request.POST.get('employee') if is_management(request.user) else request.user.id
        FollowUp.objects.create(cycle=cycle, employee_id=employee_id, author=request.user, entry_type=request.POST.get('entry_type', 'evidence'), title=request.POST.get('title', '').strip(), content=request.POST.get('content', '').strip(), next_step=request.POST.get('next_step', '').strip())
        messages.success(request, 'Acompanhamento registrado com sucesso.')
        return redirect('cycle_detail', cycle_id=cycle.id)
    users = get_user_model().objects.filter(is_active=True).order_by('first_name', 'username') if is_management(request.user) else []
    return render(request, 'shared/follow_up_form.html', {'cycle': cycle, 'users': users, 'can_manage': is_management(request.user)})


@management_required
def validation_create(request, cycle_id):
    cycle = get_object_or_404(Cycle, pk=cycle_id)
    if block_closed_cycle(request, cycle):
        return redirect('cycle_detail', cycle_id=cycle.id)
    evaluations = cycle.evaluations.select_related('employee')
    users = get_user_model().objects.filter(is_active=True).order_by('first_name', 'username')
    if request.method == 'POST':
        Validation.objects.create(cycle=cycle, evaluation_id=request.POST.get('evaluation'), validator_id=request.POST.get('validator') or request.user.id, role=request.POST.get('role', 'manager'), status='pending')
        messages.success(request, 'Validação adicionada ao fluxo.')
        return redirect('cycle_detail', cycle_id=cycle.id)
    return render(request, 'shared/validation_form.html', {'cycle': cycle, 'evaluations': evaluations, 'users': users})


@management_required
def validation_update(request, validation_id):
    validation = get_object_or_404(Validation, pk=validation_id)
    if block_closed_cycle(request, validation.cycle):
        return redirect('cycle_detail', cycle_id=validation.cycle_id)
    if request.method == 'POST':
        validation.status = request.POST.get('status', validation.status)
        validation.comment = request.POST.get('comment', '').strip()
        validation.validator = request.user
        validation.validated_at = timezone.now() if validation.status != 'pending' else None
        validation.save()
        messages.success(request, 'Validação atualizada.')
    return redirect('cycle_detail', cycle_id=validation.cycle_id)


@login_required
def evaluation_list(request):
    evaluation_type = request.GET.get('tipo', 'mid')
    if evaluation_type not in {'mid', 'final'}:
        raise Http404('Tipo de avaliação não encontrado.')

    evaluations = Evaluation.objects.select_related('cycle', 'employee', 'evaluator').filter(
        evaluation_type=evaluation_type
    )
    if is_manager(request.user):
        department = user_department(request.user)
        evaluations = evaluations.filter(employee__department_profile__department=department) if department else evaluations.none()
    elif not (is_management(request.user) or is_hr(request.user) or is_council(request.user)):
        evaluations = evaluations.filter(employee=request.user)

    evaluation_page = paginate_records(request, evaluations)
    if evaluation_type == 'final':
        for evaluation in evaluation_page:
            evaluation.performance_classification = qualitative_result(evaluation.manager_score)

    return render(request, 'shared/evaluation_list.html', {
        'evaluations': evaluation_page,
        'evaluation_type': evaluation_type,
        'evaluation_label': 'Intercalar' if evaluation_type == 'mid' else 'Final',
        'active_menu': 'evaluation_mid' if evaluation_type == 'mid' else 'evaluation_final',
        'can_create_final': evaluation_type == 'final' and is_management(request.user),
    })


@management_required
def evaluation_final_create(request):
    manager_department = user_department(request.user) if is_manager(request.user) else None
    users = get_user_model().objects.filter(is_active=True).order_by('first_name', 'username')
    if is_manager(request.user):
        users = users.filter(department_profile__department=manager_department) if manager_department else users.none()

    cycles = list(Cycle.objects.order_by('-year', '-start_date'))

    if request.method == 'POST':
        try:
            cycle_id = int(request.POST.get('cycle', ''))
            employee_id = int(request.POST.get('employee', ''))
        except (TypeError, ValueError):
            messages.error(request, 'Selecione o ciclo e o colaborador.')
            return render(request, 'shared/evaluation_final_create.html', {
                'cycles': cycles, 'users': users, 'active_menu': 'evaluation_final',
            })

        cycle = next((item for item in cycles if item.pk == cycle_id), None)
        if cycle is None:
            messages.error(request, 'O ciclo selecionado não está disponível para avaliação final.')
            return render(request, 'shared/evaluation_final_create.html', {
                'cycles': cycles, 'users': users, 'active_menu': 'evaluation_final',
            })
        employee = get_object_or_404(users, pk=employee_id)
        if Evaluation.objects.filter(cycle=cycle, employee=employee, evaluation_type='final').exists():
            messages.error(request, 'Já existe uma avaliação final para este colaborador neste ciclo.')
            return redirect(f'{reverse("evaluation_list")}?tipo=final')

        department = user_department(employee)
        evaluation = Evaluation.objects.create(
            cycle=cycle,
            employee=employee,
            evaluator=request.user,
            evaluation_type='final',
            status='pending',
            final_data=initial_final_data(
                employee=employee,
                evaluator=request.user,
                cycle=cycle,
                department_name=department.name if department else '',
            ),
        )
        messages.success(request, 'Ficha de avaliação final criada. O colaborador já pode preencher a autoavaliação.')
        return redirect('evaluation_detail', evaluation_id=evaluation.pk)

    return render(request, 'shared/evaluation_final_create.html', {
        'cycles': cycles,
        'users': users,
        'active_menu': 'evaluation_final',
    })


def _evaluation_in_manager_department(user, evaluation):
    if not is_manager(user):
        return True
    department = user_department(user)
    return bool(department and UserDepartment.objects.filter(
        user=evaluation.employee, department=department,
    ).exists())


def _can_view_evaluation(user, evaluation):
    if is_management(user):
        return _evaluation_in_manager_department(user, evaluation)
    if is_hr(user) or is_council(user):
        return True
    return evaluation.employee_id == user.id


def _final_evaluation_context(request, evaluation, data=None, errors=None, open_form_modal=False):
    data = data or final_data_for(evaluation)
    is_employee = evaluation.employee_id == request.user.id
    can_manage_final = (
        data.get('schema_version') == 2
        and is_management(request.user)
        and _evaluation_in_manager_department(request.user, evaluation)
    )
    can_homologate = (is_council(request.user) or is_administrator(request.user))
    can_employee_self_assess = (
        is_employee and evaluation.status not in {'submitted', 'validated'}
        and not data['self_assessment'].get('submitted_at')
    )
    return {
        'evaluation': evaluation,
        'final_data': data,
        'personal_rows': [
            {**row, 'input_name': f'personal_score_{index}', 'weight_percent': Decimal(row['weight']) * 100}
            for index, row in enumerate(data['personal_competencies'], 1)
        ],
        'strategic_rows': [
            {**row, 'input_name': f'strategic_score_{index}', 'weight_percent': Decimal(row['weight']) * 100}
            for index, row in enumerate(data['strategic_competencies'], 1)
        ],
        'objective_rows': [
            {**row, 'input_name': f'objective_score_{index}', 'index': index,
             'weight_percent': Decimal(row['weight']) * 100}
            for index, row in enumerate(data['objectives'], 1)
        ],
        'can_manage_final': can_manage_final and (
            evaluation.status != 'validated' or is_administrator(request.user)
        ),
        'can_homologate': can_homologate and evaluation.status in {'submitted', 'validated'},
        'can_employee_self_assess': can_employee_self_assess,
        'can_employee_closeout': is_employee and evaluation.status in {'submitted', 'validated'},
        'evaluation_label': 'Final',
        'active_menu': 'evaluation_final',
        'form_errors': errors or [],
        'open_form_modal': open_form_modal,
        'performance_classification': qualitative_result(evaluation.manager_score),
        'performance_bands': PERFORMANCE_BANDS,
    }


@login_required
def evaluation_detail(request, evaluation_id):
    evaluation = get_object_or_404(Evaluation.objects.select_related('cycle', 'employee', 'evaluator'), pk=evaluation_id)
    if not _can_view_evaluation(request.user, evaluation):
        return get_object_or_404(Evaluation, pk=-1)
    if evaluation.evaluation_type == 'final':
        data = final_data_for(evaluation)
        return render(request, 'shared/evaluation_final_detail.html', _final_evaluation_context(request, evaluation, data))
    return render(request, 'shared/evaluation_detail.html', {'evaluation': evaluation, 'can_manage': is_management(request.user)})


@management_required
def evaluation_create(request, cycle_id):
    cycle = get_object_or_404(Cycle, pk=cycle_id)
    if block_closed_cycle(request, cycle):
        return redirect('cycle_detail', cycle_id=cycle.id)
    users = get_user_model().objects.filter(is_active=True).order_by('first_name', 'username')
    if request.method == 'POST':
        evaluation_type = request.POST.get('evaluation_type', 'final')
        if evaluation_type not in {'mid', 'final'}:
            messages.error(request, 'Selecione um tipo de avaliação válido.')
            return redirect('cycle_detail', cycle_id=cycle.id)
        employee_pool = users
        if evaluation_type == 'final' and is_manager(request.user):
            department = user_department(request.user)
            employee_pool = employee_pool.filter(department_profile__department=department) if department else employee_pool.none()
        employee = get_object_or_404(employee_pool, pk=request.POST.get('employee'))
        if evaluation_type == 'final' and Evaluation.objects.filter(
            cycle=cycle, employee=employee, evaluation_type='final',
        ).exists():
            messages.error(request, 'Já existe uma avaliação final para este colaborador neste ciclo.')
            return redirect(f'{reverse("evaluation_list")}?tipo=final')
        department = user_department(employee)
        selected_evaluator = (
            request.user if evaluation_type == 'final' and is_manager(request.user)
            else get_object_or_404(users, pk=request.POST.get('evaluator')) if request.POST.get('evaluator')
            else None
        )
        evaluation_status = request.POST.get('status', 'pending')
        if evaluation_status not in {'pending', 'draft'}:
            evaluation_status = 'pending'
        Evaluation.objects.create(
            cycle=cycle,
            employee=employee,
            evaluator=selected_evaluator,
            evaluation_type=evaluation_type,
            status=evaluation_status,
            final_data=(initial_final_data(
                employee=employee,
                evaluator=selected_evaluator,
                cycle=cycle,
                department_name=department.name if department else '',
            ) if evaluation_type == 'final' else {}),
        )
        messages.success(request, 'Avaliação cadastrada com sucesso.')
        return redirect('cycle_detail', cycle_id=cycle.id)
    return render(request, 'shared/evaluation_form.html', {'cycle': cycle, 'users': users, 'editing': False})


@login_required
def evaluation_edit(request, evaluation_id):
    evaluation = get_object_or_404(Evaluation, pk=evaluation_id)
    if evaluation.evaluation_type == 'final':
        return _evaluation_final_edit(request, evaluation)
    if not is_management(request.user) and evaluation.employee_id != request.user.id:
        return get_object_or_404(Evaluation, pk=-1)
    if block_closed_cycle(request, evaluation.cycle):
        return redirect('evaluation_detail', evaluation_id=evaluation.id)
    if request.method == 'POST':
        evaluation.self_score = request.POST.get('self_score') or None
        evaluation.feedback = request.POST.get('feedback', '').strip()
        if is_management(request.user):
            evaluation.manager_score = request.POST.get('manager_score') or None
            evaluation.status = request.POST.get('status', evaluation.status)
        elif evaluation.status == 'pending':
            evaluation.status = 'draft'
        evaluation.save()
        messages.success(request, 'Avaliação atualizada com sucesso.')
        return redirect('evaluation_detail', evaluation_id=evaluation.id)
    return render(request, 'shared/evaluation_edit.html', {'evaluation': evaluation, 'can_manage': is_management(request.user)})


def _final_rating(value, label, errors):
    if value in (None, ''):
        return None
    try:
        score = Decimal(value)
    except (InvalidOperation, TypeError, ValueError):
        errors.append(f'Indique uma nota válida para {label}.')
        return None
    if score < Decimal('1') or score > Decimal('5'):
        errors.append(f'A nota de {label} deve estar entre 1 e 5.')
        return None
    return score.quantize(Decimal('0.1'))


def _final_date(value, label, errors, *, default_today=False):
    if not value:
        return timezone.localdate().isoformat() if default_today else ''
    try:
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError):
        errors.append(f'Indique uma data válida para {label}.')
        return ''


def _render_final_evaluation(request, evaluation, data, errors=None):
    evaluation.final_data = data
    return render(request, 'shared/evaluation_final_detail.html', _final_evaluation_context(
        request, evaluation, data, errors, open_form_modal=bool(errors),
    ))


def _evaluation_final_edit(request, evaluation):
    if not _can_view_evaluation(request.user, evaluation):
        return get_object_or_404(Evaluation, pk=-1)
    if request.method != 'POST':
        return redirect('evaluation_detail', evaluation_id=evaluation.pk)
    data = final_data_for(evaluation)
    action = request.POST.get('action', '')
    errors = []

    if action in {'save_self', 'submit_self'}:
        allowed = (
            evaluation.employee_id == request.user.id
            and evaluation.status not in {'submitted', 'validated'}
            and not data['self_assessment'].get('submitted_at')
        )
        if not allowed:
            return HttpResponseForbidden('Esta autoavaliação já foi enviada ou não pertence ao utilizador.')
        score = _final_rating(request.POST.get('self_score'), 'autoavaliação', errors)
        justification = request.POST.get('self_justification', '').strip()[:5000]
        if action == 'submit_self' and score is None and not errors:
            errors.append('Informe a nota da autoavaliação antes de a enviar.')
        if errors:
            evaluation.self_score = score
            data['self_assessment']['justification'] = justification
            return _render_final_evaluation(request, evaluation, data, errors)
        if score is not None:
            evaluation.self_score = score
        data['self_assessment']['justification'] = justification
        if action == 'submit_self':
            data['self_assessment']['submitted_at'] = timezone.now().isoformat()
        if evaluation.status == 'pending':
            evaluation.status = 'draft'
        evaluation.final_data = data
        evaluation.save(update_fields=['self_score', 'domain', 'final_data', 'updated_at'])
        messages.success(request, 'Autoavaliação enviada.' if action == 'submit_self' else 'Autoavaliação guardada.')
        return redirect('evaluation_detail', evaluation_id=evaluation.pk)

    if action in {'save_manager', 'submit_manager'}:
        allowed = (
            is_management(request.user)
            and _evaluation_in_manager_department(request.user, evaluation)
            and (evaluation.status != 'validated' or is_administrator(request.user))
            and data.get('schema_version') == 2
        )
        if not allowed:
            return HttpResponseForbidden('Não tem permissão para preencher esta avaliação final.')

        identity = data['identification']
        for key in ('evaluator_position', 'evaluator_number', 'employee_position', 'employee_number'):
            identity[key] = request.POST.get(key, '').strip()[:160]

        for index, row in enumerate(data['personal_competencies'], 1):
            score = _final_rating(request.POST.get(f'personal_score_{index}'), row['label'], errors)
            row['score'] = str(score) if score is not None else ''
        for index, row in enumerate(data['strategic_competencies'], 1):
            score = _final_rating(request.POST.get(f'strategic_score_{index}'), row['label'], errors)
            row['score'] = str(score) if score is not None else ''
        for index, row in enumerate(data['objectives'], 1):
            if index > 2:
                row['label'] = request.POST.get(f'objective_label_{index}', row['label']).strip()[:160] or row['label']
            row['expectation'] = request.POST.get(f'objective_expectation_{index}', '').strip()[:1000]
            score = _final_rating(request.POST.get(f'objective_score_{index}'), row['label'], errors)
            row['score'] = str(score) if score is not None else ''

        data['not_evaluated']['checked'] = request.POST.get('not_evaluated') == 'yes'
        data['not_evaluated']['reason'] = request.POST.get('not_evaluated_reason', '').strip()[:5000]
        data['training']['areas'] = request.POST.get('training_areas', '').strip()[:5000]
        data['training']['actions'] = request.POST.get('training_actions', '').strip()[:5000]
        data['communication']['meeting_date'] = _final_date(
            request.POST.get('meeting_date'), 'reunião de avaliação', errors,
        )
        data['communication']['observations'] = request.POST.get('communication_observations', '').strip()[:5000]
        data['overall_feedback'] = request.POST.get('overall_feedback', '').strip()[:5000]
        evaluation.feedback = data['overall_feedback']

        data['objectives'] = apply_objective_weights(data['objectives'])
        total_score, score_summary = calculate_final_score(evaluation, data)
        if action == 'submit_manager':
            if data['not_evaluated']['checked']:
                if not data['not_evaluated']['reason']:
                    errors.append('Justifique o motivo da não avaliação.')
            else:
                if evaluation.self_score is None:
                    errors.append('O colaborador ainda não enviou a autoavaliação.')
                if any(not row['score'] for row in data['personal_competencies']):
                    errors.append('Preencha as três competências pessoais e relacionais.')
                if any(not row['score'] for row in data['strategic_competencies']):
                    errors.append('Preencha as três competências estratégicas, operacionais e técnicas.')
                if any(not row['score'] for row in data['objectives'][:2]):
                    errors.append('Preencha as notas dos objetivos organizacional e departamental.')
                individual_count = sum(
                    1 for row in data['objectives'][2:5] if row.get('score') not in (None, '')
                )
                if individual_count not in (2, 3):
                    errors.append('Preencha as notas de dois ou três objetivos individuais.')
                if total_score is None and not errors:
                    errors.append('Não foi possível calcular a nota global. Confira as notas da ficha.')
        if errors:
            return _render_final_evaluation(request, evaluation, data, errors)

        evaluation.manager_score = None if data['not_evaluated']['checked'] else total_score
        data['score_summary'] = {} if data['not_evaluated']['checked'] else score_summary
        if action == 'submit_manager':
            evaluation.status = 'submitted'
        elif evaluation.status == 'pending':
            evaluation.status = 'draft'
        evaluation.final_data = data
        if not evaluation.evaluator_id:
            evaluation.evaluator = request.user
            identity['evaluator_name'] = request.user.get_full_name() or request.user.get_username()
        evaluation.save(update_fields=['domain', 'evaluator', 'manager_score', 'feedback', 'final_data', 'updated_at'])
        messages.success(
            request,
            'Avaliação enviada para homologação.' if action == 'submit_manager' else 'Ficha final guardada.',
        )
        return redirect('evaluation_detail', evaluation_id=evaluation.pk)

    if action == 'homologate':
        allowed = is_council(request.user) or is_administrator(request.user)
        decision = request.POST.get('homologation_decision', '')
        if not allowed or evaluation.status not in {'submitted', 'validated'} or decision not in {'approved', 'returned'}:
            return HttpResponseForbidden('Não é possível homologar esta avaliação.')
        data['homologation']['date'] = _final_date(
            request.POST.get('homologation_date'), 'homologação', errors, default_today=True,
        )
        data['homologation']['decision'] = decision
        data['homologation']['note'] = request.POST.get('homologation_note', '').strip()[:5000]
        data['homologation']['signed_by'] = request.user.get_full_name() or request.user.get_username()
        data['appeal']['decision'] = request.POST.get('appeal_decision', '').strip()[:5000]
        data['hierarchical_appeal']['decision'] = request.POST.get('hierarchical_appeal_decision', '').strip()[:5000]
        if errors:
            return _render_final_evaluation(request, evaluation, data, errors)
        evaluation.status = 'validated' if decision == 'approved' else 'submitted'
        evaluation.final_data = data
        evaluation.save(update_fields=['domain', 'final_data', 'updated_at'])
        validation = Validation.objects.filter(evaluation=evaluation, role='council').first()
        if validation is None:
            validation = Validation(cycle=evaluation.cycle, evaluation=evaluation, role='council')
        validation.validator = request.user
        validation.status = 'approved' if decision == 'approved' else 'returned'
        validation.comment = data['homologation']['note']
        validation.validated_at = timezone.now()
        validation.save()
        messages.success(request, 'Avaliação final homologada.' if decision == 'approved' else 'Avaliação devolvida para revisão.')
        return redirect('evaluation_detail', evaluation_id=evaluation.pk)

    if action == 'employee_closeout':
        if evaluation.employee_id != request.user.id or evaluation.status not in {'submitted', 'validated'}:
            return HttpResponseForbidden('Não é possível atualizar este encerramento.')
        communication = data['communication']
        if request.POST.get('communication_ack') == 'yes':
            communication['employee_ack_date'] = _final_date(
                request.POST.get('communication_ack_date'), 'conhecimento da avaliação', errors, default_today=True,
            )
        communication['employee_observation'] = request.POST.get('employee_observation', '').strip()[:5000]
        if evaluation.status == 'validated':
            if request.POST.get('final_ack') == 'yes':
                communication['final_ack_date'] = _final_date(
                    request.POST.get('final_ack_date'), 'conhecimento da homologação', errors, default_today=True,
                )
            for key, filed_field, date_field in (
                ('appeal', 'appeal_filed', 'appeal_date'),
                ('hierarchical_appeal', 'hierarchical_appeal_filed', 'hierarchical_appeal_date'),
            ):
                value = request.POST.get(filed_field, '')
                if value not in {'yes', 'no', ''}:
                    errors.append('Selecione Sim ou Não para cada reclamação ou recurso.')
                data[key]['filed'] = value
                data[key]['date'] = _final_date(request.POST.get(date_field), 'reclamação/recurso', errors)
        if errors:
            return _render_final_evaluation(request, evaluation, data, errors)
        evaluation.final_data = data
        evaluation.save(update_fields=['final_data', 'updated_at'])
        messages.success(request, 'Conhecimento e resposta registados na ficha.')
        return redirect('evaluation_detail', evaluation_id=evaluation.pk)

    return HttpResponseForbidden('Ação de avaliação final desconhecida.')


@management_required
def evaluation_delete(request, evaluation_id):
    evaluation = get_object_or_404(Evaluation, pk=evaluation_id)
    if block_closed_cycle(request, evaluation.cycle):
        return redirect('evaluation_detail', evaluation_id=evaluation.id)
    if request.method == 'POST':
        cycle_id = evaluation.cycle_id
        evaluation.delete()
        messages.success(request, 'Avaliação removida com sucesso.')
        return redirect('cycle_detail', cycle_id=cycle_id)
    return render(request, 'shared/confirm_delete.html', {'object': evaluation, 'object_type': 'avaliação', 'cancel_url': 'evaluation_detail', 'cancel_id': evaluation.id})
