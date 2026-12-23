from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone
from django.utils.functional import cached_property


class ActiveRecordQuerySet(models.QuerySet):
    def delete(self):
        count = 0
        details = {}
        for instance in self.iterator():
            instance.delete()
            count += 1
            label = instance._meta.label
            details[label] = details.get(label, 0) + 1
        return count, details

    def hard_delete(self):
        return super().delete()


class ActiveRecordManager(models.Manager.from_queryset(ActiveRecordQuerySet)):
    def get_queryset(self):
        return super().get_queryset().filter(
            record_domain__category='record', record_domain__code='active'
        )


class ActiveRecord(models.Model):
    record_domain = models.ForeignKey(
        'Domain', db_column='record_domain_id', on_delete=models.PROTECT,
        related_name='%(app_label)s_%(class)s_records',
        verbose_name='estado do registo',
    )

    objects = ActiveRecordManager()
    all_objects = models.Manager()

    @property
    def is_active(self):
        state = getattr(self, 'record_domain', None)
        return bool(state and state.category == 'record' and state.code == 'active')

    @is_active.setter
    def is_active(self, value):
        self.record_domain = get_domain('record', 'active' if value else 'inactive')

    def save(self, *args, **kwargs):
        if not self.record_domain_id:
            self.record_domain = get_domain('record', 'active')
        super().save(*args, **kwargs)

    def delete(self, using=None, keep_parents=False):
        if not self.is_active:
            return 0, {}
        self.record_domain = get_domain('record', 'inactive')
        self.save(using=using, update_fields=['record_domain'])
        return 1, {self._meta.label: 1}

    def restore(self, using=None):
        self.record_domain = get_domain('record', 'active')
        self.save(using=using, update_fields=['record_domain'])

    class Meta:
        abstract = True


class DomainStatusMixin:
    STATUS_DOMAIN_CATEGORY = ''
    DEFAULT_DOMAIN_CODE = ''

    @property
    def status(self):
        if self.domain_id and self.domain.category == self.STATUS_DOMAIN_CATEGORY:
            return self.domain.code
        return self.DEFAULT_DOMAIN_CODE

    @status.setter
    def status(self, value):
        self.domain = get_domain(self.STATUS_DOMAIN_CATEGORY, value)

    def get_status_display(self):
        automatic_label = getattr(self, 'automatic_status_display', None)
        if automatic_label:
            return automatic_label
        return dict(getattr(self, 'STATUS_CHOICES', ())).get(self.status, self.status)

    def save(self, *args, **kwargs):
        if not self.domain_id:
            self.domain = get_domain(self.STATUS_DOMAIN_CATEGORY, self.DEFAULT_DOMAIN_CODE)
        super().save(*args, **kwargs)


def mark_inactive(queryset):
    inactive_state = get_domain('record', 'inactive')
    queryset.update(record_domain_id=inactive_state.pk)


class SystemNotificationRead(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='read_system_notifications',
        verbose_name='utilizador',
    )
    notification_key = models.CharField('chave da notificação', max_length=200)
    read_at = models.DateTimeField('visualizada em', auto_now_add=True)

    class Meta:
        db_table = 'system_notification_reads'
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'notification_key'],
                name='uniq_system_notification_read_user_key',
            ),
        ]
        ordering = ['-read_at']
        verbose_name = 'notificação visualizada'
        verbose_name_plural = 'notificações visualizadas'

class Cycle(DomainStatusMixin, ActiveRecord):
    STATUS_CHOICES = [('active', 'Em andamento'), ('closed', 'Encerrado'), ('planned', 'Planejado')]
    STATUS_DOMAIN_CATEGORY = 'cycle'
    DEFAULT_DOMAIN_CODE = 'active'
    name = models.CharField('nome', max_length=120)
    year = models.PositiveIntegerField('ano')
    start_date = models.DateField('início')
    end_date = models.DateField('fim')
    domain = models.ForeignKey('Domain', on_delete=models.PROTECT, related_name='cycles', verbose_name='estado')

    class Meta:
        ordering = ['-year', '-start_date']
        verbose_name = 'ciclo'
        verbose_name_plural = 'ciclos'

    def __str__(self):
        return f'{self.name} {self.year}'

    @property
    def reopen_min_date(self):
        """Primeiro dia permitido ao prorrogar um ciclo encerrado."""
        from datetime import timedelta
        return max(timezone.localdate(), self.end_date) + timedelta(days=1)

    def save(self, *args, **kwargs):
        if not self.domain_id:
            self.domain = get_domain('cycle', self.DEFAULT_DOMAIN_CODE)
        super().save(*args, **kwargs)

    def delete(self, using=None, keep_parents=False):
        institutional_ids = InstitutionalObjective.all_objects.filter(cycle=self).values_list('id', flat=True)
        department_ids = DepartmentObjective.all_objects.filter(
            institutional_objective_id__in=institutional_ids
        ).values_list('id', flat=True)
        individual_ids = IndividualObjective.all_objects.filter(
            department_objective_id__in=department_ids
        ).values_list('id', flat=True)
        mark_inactive(RegistoOcorrencia.all_objects.filter(individual_objective_id__in=individual_ids))
        mark_inactive(IndividualObjective.all_objects.filter(id__in=individual_ids))
        mark_inactive(AprovacaoTarefa.all_objects.filter(department_objective_id__in=department_ids))
        mark_inactive(DepartmentObjective.all_objects.filter(id__in=department_ids))
        mark_inactive(InstitutionalObjective.all_objects.filter(id__in=institutional_ids))
        mark_inactive(Validation.all_objects.filter(evaluation__cycle=self))
        mark_inactive(Evaluation.all_objects.filter(cycle=self))
        mark_inactive(Objective.all_objects.filter(cycle=self))
        mark_inactive(FollowUp.all_objects.filter(cycle=self))
        super().delete(using=using, keep_parents=keep_parents)

    @property
    def automatic_status(self):
        if self.domain_id and self.domain.category == 'cycle' and self.domain.code == 'closed':
            return 'closed'
        today = timezone.localdate()
        if today < self.start_date:
            return 'planned'
        if today <= self.end_date:
            return 'active'
        return 'closed'

    @property
    def is_open(self):
        return self.automatic_status != 'closed'

    @cached_property
    def last_completion_window_opened_at(self):
        changes = HistoricoOperacao.objects.filter(
            modelo=self._meta.label,
            objeto_id=str(self.pk),
            acao__in=('editar', 'reabrir'),
        ).values_list('acao', 'descricao', 'data_criacao', 'dados_anteriores', 'dados_novos')
        for action, description, changed_at, before, after in changes.iterator():
            if action == 'reabrir' and description.startswith('Ciclo reaberto e prorrogado de '):
                return changed_at
            old_end = (before or {}).get('end_date')
            new_end = (after or {}).get('end_date')
            change_date = timezone.localdate(changed_at).isoformat()
            if old_end and new_end and old_end < change_date <= new_end:
                return changed_at
        return None

    @property
    def automatic_status_display(self):
        return dict(self.STATUS_CHOICES)[self.automatic_status]

    @property
    def schedule_flag(self):
        today = timezone.localdate()
        if today > self.end_date:
            return 'overdue'
        if today < self.start_date:
            return 'upcoming'
        return 'warning' if (self.end_date - today).days <= 7 else 'adequate'

    @property
    def schedule_flag_display(self):
        today = timezone.localdate()
        if self.schedule_flag == 'overdue':
            days = (today - self.end_date).days
            return f'Data limite ultrapassada há {days} dia{"s" if days != 1 else ""}'
        if self.schedule_flag == 'upcoming':
            days = (self.start_date - today).days
            return f'Inicia em {days} dia{"s" if days != 1 else ""}'
        days = (self.end_date - today).days
        if days == 0:
            return 'Data limite: hoje'
        if self.schedule_flag == 'warning':
            return f'Alerta: faltam {days} dia{"s" if days != 1 else ""}'
        return f'{days} dias restantes'

class Evaluation(DomainStatusMixin, ActiveRecord):
    TYPE_CHOICES = [('mid', 'Intercalar'), ('final', 'Final')]
    STATUS_CHOICES = [('pending', 'Pendente'), ('draft', 'Em preenchimento'), ('submitted', 'Enviada'), ('validated', 'Validada')]
    STATUS_DOMAIN_CATEGORY = 'evaluation'
    DEFAULT_DOMAIN_CODE = 'pending'
    cycle = models.ForeignKey(Cycle, on_delete=models.CASCADE, related_name='evaluations')
    employee = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='evaluations_received')
    evaluator = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='evaluations_made')
    domain = models.ForeignKey('Domain', on_delete=models.PROTECT, related_name='evaluations', verbose_name='estado')
    evaluation_type = models.CharField('tipo', max_length=10, choices=TYPE_CHOICES)
    self_score = models.DecimalField('nota de autoavaliação', max_digits=4, decimal_places=1, null=True, blank=True)
    manager_score = models.DecimalField('nota da chefia', max_digits=4, decimal_places=2, null=True, blank=True)
    feedback = models.TextField('feedback', blank=True)
    final_data = models.JSONField('dados da ficha final', default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']
        verbose_name = 'avaliação'
        verbose_name_plural = 'avaliações'

    @property
    def display_score(self):
        return self.manager_score or self.self_score

    def delete(self, using=None, keep_parents=False):
        mark_inactive(Validation.all_objects.filter(evaluation=self))
        super().delete(using=using, keep_parents=keep_parents)


class Objective(DomainStatusMixin, ActiveRecord):
    CATEGORY_CHOICES = [('organizational', 'Organizacional'), ('departmental', 'Departamental'), ('individual', 'Individual')]
    STATUS_CHOICES = [('draft', 'Rascunho'), ('active', 'Em andamento'), ('completed', 'Concluído')]
    STATUS_DOMAIN_CATEGORY = 'objective'
    DEFAULT_DOMAIN_CODE = 'draft'
    cycle = models.ForeignKey(Cycle, on_delete=models.CASCADE, related_name='objectives')
    employee = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='objectives', null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='objectives_created')
    domain = models.ForeignKey('Domain', on_delete=models.PROTECT, related_name='legacy_objectives', verbose_name='estado')
    category = models.CharField('nível', max_length=20, choices=CATEGORY_CHOICES)
    title = models.CharField('título', max_length=160)
    description = models.TextField('descrição')
    measure = models.CharField('indicador de sucesso', max_length=220, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['category', '-updated_at']
        verbose_name = 'objetivo'
        verbose_name_plural = 'objetivos'

    def __str__(self):
        return self.title


class FollowUp(ActiveRecord):
    TYPE_CHOICES = [('evidence', 'Evidência'), ('feedback', 'Feedback'), ('adjustment', 'Ajuste de rota')]
    cycle = models.ForeignKey(Cycle, on_delete=models.CASCADE, related_name='follow_ups')
    employee = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='follow_ups')
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='follow_ups_authored')
    entry_type = models.CharField('tipo', max_length=15, choices=TYPE_CHOICES)
    title = models.CharField('título', max_length=160)
    content = models.TextField('registro')
    next_step = models.CharField('próximo passo', max_length=220, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'acompanhamento'
        verbose_name_plural = 'acompanhamentos'


class Validation(DomainStatusMixin, ActiveRecord):
    STATUS_CHOICES = [('pending', 'Pendente'), ('approved', 'Aprovada'), ('returned', 'Devolvida')]
    ROLE_CHOICES = [('manager', 'Chefia imediata'), ('hr', 'Recursos Humanos'), ('council', 'Conselho de Administração')]
    STATUS_DOMAIN_CATEGORY = 'validation'
    DEFAULT_DOMAIN_CODE = 'pending'
    cycle = models.ForeignKey(Cycle, on_delete=models.CASCADE, related_name='validations')
    evaluation = models.ForeignKey(Evaluation, on_delete=models.CASCADE, related_name='validations')
    validator = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='validations_made')
    domain = models.ForeignKey('Domain', on_delete=models.PROTECT, related_name='validations', verbose_name='estado')
    role = models.CharField('papel', max_length=15, choices=ROLE_CHOICES)
    comment = models.TextField('comentário', blank=True)
    validated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['domain__code', 'role']
        verbose_name = 'validação'
        verbose_name_plural = 'validações'


class InstitutionalObjective(DomainStatusMixin, ActiveRecord):
    STATUS_CHOICES = [('draft', 'Rascunho'), ('active', 'Em andamento'), ('completed', 'Concluído')]
    STATUS_DOMAIN_CATEGORY = 'objective'
    DEFAULT_DOMAIN_CODE = 'active'
    cycle = models.ForeignKey(Cycle, on_delete=models.CASCADE, related_name='institutional_objectives')
    domain = models.ForeignKey('Domain', on_delete=models.PROTECT, related_name='institutional_objectives', verbose_name='estado')
    description = models.CharField('descrição', max_length=200)
    date_created = models.DateTimeField('data de criação', auto_now_add=True)
    date_update = models.DateTimeField('data de atualização', auto_now=True)

    class Meta:
        ordering = ['-date_created']
        verbose_name = 'objetivo institucional'
        verbose_name_plural = 'objetivos institucionais'

    def __str__(self):
        return self.description

    def delete(self, using=None, keep_parents=False):
        department_ids = DepartmentObjective.all_objects.filter(
            institutional_objective=self
        ).values_list('id', flat=True)
        individual_ids = IndividualObjective.all_objects.filter(
            department_objective_id__in=department_ids
        ).values_list('id', flat=True)
        mark_inactive(RegistoOcorrencia.all_objects.filter(individual_objective_id__in=individual_ids))
        mark_inactive(IndividualObjective.all_objects.filter(id__in=individual_ids))
        mark_inactive(AprovacaoTarefa.all_objects.filter(department_objective_id__in=department_ids))
        mark_inactive(DepartmentObjective.all_objects.filter(id__in=department_ids))
        super().delete(using=using, keep_parents=keep_parents)

    @property
    def automatic_status(self):
        if self.status == 'completed':
            return 'completed'
        if self.cycle.automatic_status == 'closed':
            return 'completed'
        return self.status

    @property
    def is_open(self):
        return self.automatic_status != 'completed'

    @property
    def automatic_status_display(self):
        return dict(self.STATUS_CHOICES)[self.automatic_status]

    @property
    def cycle_locked(self):
        return self.cycle.automatic_status == 'closed'

    @property
    def edit_deadline_passed(self):
        today = timezone.localdate()
        return self.cycle.end_date < today

class Department(ActiveRecord):
    name = models.CharField('nome', max_length=120, unique=True)
    code = models.CharField('código', max_length=30, unique=True)
    description = models.TextField('descrição', blank=True)
    date_created = models.DateTimeField('data de criação', auto_now_add=True)
    date_update = models.DateTimeField('data de atualização', auto_now=True)

    class Meta:
        ordering = ['name']
        verbose_name = 'departamento'
        verbose_name_plural = 'departamentos'

    def __str__(self):
        return f'{self.code} - {self.name}'


class UserDepartment(ActiveRecord):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='department_profile',
        verbose_name='utilizador',
    )
    department = models.ForeignKey(
        Department,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='users',
        verbose_name='departamento',
    )

    class Meta:
        verbose_name = 'departamento do utilizador'
        verbose_name_plural = 'departamentos dos utilizadores'

    def __str__(self):
        return f'{self.user} - {self.department or "Sem departamento"}'


class AprovacaoTarefa(DomainStatusMixin, ActiveRecord):
    STATUS_DOMAIN_CATEGORY = 'department_approval'
    DEFAULT_DOMAIN_CODE = 'pending_approval'
    obs = models.CharField('observação', max_length=200)
    department_objective = models.ForeignKey(
        'DepartmentObjective',
        db_column='objetivo_departtamento_id',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='approval_history',
        verbose_name='objetivo departamental',
    )
    domain = models.ForeignKey(
        'Domain',
        on_delete=models.PROTECT,
        related_name='aprovacoes_tarefas',
        verbose_name='estado da aprovação',
    )
    date_created = models.DateTimeField('data de criação', auto_now_add=True)
    date_update = models.DateTimeField('data de atualização', auto_now=True)

    class Meta:
        db_table = 'aprovacao_tarefas'
        ordering = ['-date_created', '-id']
        verbose_name = 'aprovação de tarefa'
        verbose_name_plural = 'aprovações de tarefas'

    def __str__(self):
        return self.obs


class DepartmentObjective(DomainStatusMixin, ActiveRecord):
    STATUS_CHOICES = [('draft', 'Rascunho'), ('active', 'Em andamento'), ('completed', 'Concluído')]
    STATUS_DOMAIN_CATEGORY = 'objective'
    DEFAULT_DOMAIN_CODE = 'active'
    institutional_objective = models.ForeignKey(InstitutionalObjective, on_delete=models.CASCADE, related_name='department_objectives')
    department = models.ForeignKey(Department, on_delete=models.SET_NULL, null=True, blank=True, related_name='objectives', verbose_name='departamento')
    domain = models.ForeignKey('Domain', on_delete=models.PROTECT, related_name='department_objectives', verbose_name='estado')
    description = models.CharField('descrição', max_length=200)
    percentagem = models.DecimalField(
        'percentagem', max_digits=5, decimal_places=2, default=0,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
    )
    date_created = models.DateTimeField('data de criação', auto_now_add=True)
    date_update = models.DateTimeField('data de atualização', auto_now=True)

    class Meta:
        ordering = ['-date_created']
        verbose_name = 'objetivo departamental'
        verbose_name_plural = 'objetivos departamentais'

    def __str__(self):
        return self.description

    def delete(self, using=None, keep_parents=False):
        individual_ids = IndividualObjective.all_objects.filter(
            department_objective=self
        ).values_list('id', flat=True)
        mark_inactive(RegistoOcorrencia.all_objects.filter(individual_objective_id__in=individual_ids))
        mark_inactive(IndividualObjective.all_objects.filter(id__in=individual_ids))
        mark_inactive(AprovacaoTarefa.all_objects.filter(department_objective=self))
        super().delete(using=using, keep_parents=keep_parents)

    @property
    def automatic_status(self):
        if self.status == 'completed':
            return 'completed'
        if self.institutional_objective.cycle.automatic_status == 'closed':
            return 'completed'
        return self.status

    @property
    def is_open(self):
        return self.automatic_status != 'completed'

    @property
    def automatic_status_display(self):
        return dict(self.STATUS_CHOICES)[self.automatic_status]

    @property
    def approval_status(self):
        approval = self.latest_approval
        if not approval or not approval.domain_id:
            return 'pending_approval'
        if approval.domain.category == 'department_approval' and approval.domain.code == 'approved':
            return 'approved'
        if approval.domain.category == 'department_approval' and approval.domain.code == 'rejected':
            return 'rejected'
        return 'pending_approval'

    @property
    def listing_status(self):
        if self.approval_status == 'pending_approval':
            return 'pending-approval'
        if self.approval_status == 'rejected':
            return 'rejected'
        return self.automatic_status

    @property
    def listing_status_display(self):
        if self.approval_status == 'pending_approval':
            return 'Por aprovar'
        if self.approval_status == 'rejected':
            return 'Rejeitado'
        return self.automatic_status_display

    @property
    def can_be_edited(self):
        return (
            not self.cycle_locked
            and (self.automatic_status != 'completed' or self.approval_status == 'rejected')
        )

    @property
    def cycle_locked(self):
        return self.institutional_objective.cycle.automatic_status == 'closed'

    @property
    def edit_deadline_passed(self):
        today = timezone.localdate()
        return self.institutional_objective.cycle.end_date < today

    @property
    def has_admin_feedback(self):
        return bool(self.approval_comments)

    @property
    def is_approved(self):
        return self.approval_status == 'approved'

    @property
    def approval_entries(self):
        if not hasattr(self, '_approval_entries_cache'):
            self._approval_entries_cache = list(self.approval_history.all())
        return self._approval_entries_cache

    @property
    def latest_approval(self):
        return self.approval_entries[0] if self.approval_entries else None

    @property
    def approval_comments(self):
        return [
            entry for entry in self.approval_entries
            if entry.obs.strip()
            and not entry.obs.strip().casefold().startswith('aprovado por ')
        ]


class IndividualObjective(DomainStatusMixin, ActiveRecord):
    STATUS_CHOICES = [('draft', 'Rascunho'), ('active', 'Em andamento'), ('completed', 'Concluído')]
    STATUS_DOMAIN_CATEGORY = 'objective'
    DEFAULT_DOMAIN_CODE = 'draft'
    department_objective = models.ForeignKey(DepartmentObjective, on_delete=models.CASCADE, related_name='individual_objectives')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='individual_objectives')
    domain = models.ForeignKey('Domain', on_delete=models.PROTECT, related_name='individual_objectives', verbose_name='estado')
    description = models.CharField('descrição', max_length=200)
    start_date = models.DateField('data de início', null=True, blank=True)
    end_date = models.DateField('data de fim', null=True, blank=True)
    percentagem = models.DecimalField(
        'percentagem',
        max_digits=5,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
    )
    date_created = models.DateTimeField('data de criação', auto_now_add=True)
    date_update = models.DateTimeField('data de atualização', auto_now=True)

    class Meta:
        ordering = ['-date_created']
        verbose_name = 'objetivo individual'
        verbose_name_plural = 'objetivos individuais'

    def __str__(self):
        return self.description

    def delete(self, using=None, keep_parents=False):
        mark_inactive(RegistoOcorrencia.all_objects.filter(individual_objective=self))
        super().delete(using=using, keep_parents=keep_parents)

    @property
    def automatic_status(self):
        if self.status == 'completed' or self.department_objective.institutional_objective.cycle.automatic_status == 'closed':
            return 'completed'
        return self.status

    @property
    def automatic_status_display(self):
        return dict(self.STATUS_CHOICES)[self.automatic_status]

    @property
    def cycle_locked(self):
        return self.department_objective.institutional_objective.cycle.automatic_status == 'closed'

    @property
    def edit_deadline_passed(self):
        today = timezone.localdate()
        return self.department_objective.institutional_objective.cycle.end_date < today or (self.end_date is not None and self.end_date < today)

    @property
    def can_complete(self):
        cycle = self.department_objective.institutional_objective.cycle
        today = timezone.localdate()
        if self.status == 'completed' or not cycle.is_open or cycle.end_date < today:
            return False
        if self.end_date is None or self.end_date >= today:
            return True
        reopened_at = cycle.last_completion_window_opened_at
        return (
            reopened_at is not None
            and self.date_created <= reopened_at
            and self.end_date <= timezone.localdate(reopened_at)
        )


    @property
    def schedule_flag(self):
        if not self.start_date or not self.end_date:
            return 'missing'
        today = timezone.localdate()
        if today > self.end_date:
            return 'overdue'
        if today < self.start_date:
            return 'upcoming'
        return 'warning' if (self.end_date - today).days <= 7 else 'adequate'

    @property
    def schedule_flag_display(self):
        flag = self.schedule_flag
        if flag == 'missing':
            return 'Prazo não definido'
        today = timezone.localdate()
        if flag == 'overdue':
            days = (today - self.end_date).days
            return f'Data limite ultrapassada há {days} dia{"s" if days != 1 else ""}'
        if flag == 'upcoming':
            days = (self.start_date - today).days
            return f'Inicia em {days} dia{"s" if days != 1 else ""}'
        days = (self.end_date - today).days
        if days == 0:
            return 'Data limite: hoje'
        if flag == 'warning':
            return f'Alerta: faltam {days} dia{"s" if days != 1 else ""}'
        return f'{days} dias restantes'

    @property
    def can_register_occurrence(self):
        if self.status != 'active' or not self.start_date or not self.end_date:
            return False
        today = timezone.localdate()
        return (
            self.department_objective.institutional_objective.cycle.automatic_status != 'closed'
            and self.start_date <= today <= self.end_date
        )


class RegistoOcorrencia(ActiveRecord):
    description = models.CharField('descrição', max_length=200)
    individual_objective = models.ForeignKey(
        IndividualObjective,
        on_delete=models.CASCADE,
        related_name='occurrence_records',
        db_column='objetivo_individual_id',
        verbose_name='objetivo individual',
    )
    date_created = models.DateTimeField('data de criação', auto_now_add=True)
    date_update = models.DateTimeField('data de atualização', auto_now=True)

    class Meta:
        db_table = 'registo_ocorrencia'
        ordering = ['-date_created']
        verbose_name = 'registo de ocorrência'
        verbose_name_plural = 'registos de ocorrências'

    def __str__(self):
        return self.description


class Domain(ActiveRecord):
    category = models.CharField('categoria', max_length=40)
    code = models.CharField('código', max_length=40)
    description = models.CharField('descrição', max_length=100)
    domain_description = models.CharField('descrição do domínio', max_length=100)
    date_created = models.DateTimeField('data de criação', auto_now_add=True)
    date_update = models.DateTimeField('data de atualização', auto_now=True)

    class Meta:
        db_table = 'domain'
        ordering = ['category', 'description']
        constraints = [
            models.UniqueConstraint(fields=['category', 'code'], name='uniq_domain_category_code'),
        ]
        verbose_name = 'domínio'
        verbose_name_plural = 'domínios'

    def __str__(self):
        return self.description


DOMAIN_LABELS = {
    ('record', 'active'): ('Ativo', 'Registo disponível no sistema'),
    ('record', 'inactive'): ('Inativo', 'Registo eliminado logicamente'),
    ('cycle', 'active'): ('Em andamento', 'Ciclo em andamento'),
    ('cycle', 'planned'): ('Planejado', 'Ciclo planeado'),
    ('cycle', 'closed'): ('Encerrado', 'Ciclo encerrado'),
    ('objective', 'draft'): ('Rascunho', 'Objetivo em preparação'),
    ('objective', 'active'): ('Em andamento', 'Objetivo em andamento'),
    ('objective', 'completed'): ('Concluído', 'Objetivo concluído'),
    ('evaluation', 'pending'): ('Pendente', 'Avaliação pendente'),
    ('evaluation', 'draft'): ('Em preenchimento', 'Avaliação em preenchimento'),
    ('evaluation', 'submitted'): ('Enviada', 'Avaliação enviada'),
    ('evaluation', 'validated'): ('Validada', 'Avaliação validada'),
    ('validation', 'pending'): ('Pendente', 'Validação pendente'),
    ('validation', 'approved'): ('Aprovada', 'Validação aprovada'),
    ('validation', 'returned'): ('Devolvida', 'Validação devolvida'),
    ('department_approval', 'pending_approval'): ('Por aprovar', 'Objetivo departamental por aprovar'),
    ('department_approval', 'approved'): ('Aprovado', 'Objetivo departamental aprovado'),
    ('department_approval', 'rejected'): ('Rejeitado', 'Objetivo departamental rejeitado'),
}


def get_domain(category, code):
    domain = Domain.all_objects.filter(category=category, code=code).first()
    if domain:
        return domain
    description, details = DOMAIN_LABELS.get((category, code), (code.replace('_', ' ').capitalize(), category))
    domain = Domain(category=category, code=code, description=description, domain_description=details)
    domain.save()
    return domain


class HistoricoOperacao(models.Model):
    ACAO_CHOICES = [
        ('criar', 'Criar'),
        ('editar', 'Editar'),
        ('eliminar', 'Eliminar'),
        ('restaurar', 'Restaurar'),
        ('aprovar', 'Aprovar'),
        ('rejeitar', 'Rejeitar'),
        ('concluir', 'Concluir'),
        ('reabrir', 'Reabrir'),
        ('login', 'Iniciar sessão'),
        ('logout', 'Terminar sessão'),
        ('login_falhou', 'Falha de autenticação'),
    ]

    utilizador = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='operacoes_registadas',
    )
    acao = models.CharField('ação', max_length=20, choices=ACAO_CHOICES)
    modelo = models.CharField('modelo', max_length=100, blank=True)
    objeto_id = models.CharField('ID do objeto', max_length=100, blank=True)
    descricao_objeto = models.CharField('descrição do objeto', max_length=255, blank=True)
    dados_anteriores = models.JSONField('dados anteriores', null=True, blank=True)
    dados_novos = models.JSONField('dados novos', null=True, blank=True)
    descricao = models.TextField('descrição', blank=True)
    endereco_ip = models.GenericIPAddressField('endereço IP', null=True, blank=True)
    user_agent = models.TextField('navegador/dispositivo', blank=True)
    rota = models.CharField('rota', max_length=255, blank=True)
    metodo_http = models.CharField('método HTTP', max_length=10, blank=True)
    data_criacao = models.DateTimeField('data de criação', auto_now_add=True, db_index=True)

    class Meta:
        db_table = 'historico_operacoes'
        ordering = ['-data_criacao', '-id']
        verbose_name = 'histórico de operação'
        verbose_name_plural = 'histórico de operações'
        indexes = [
            models.Index(fields=['utilizador', 'data_criacao']),
            models.Index(fields=['acao', 'data_criacao']),
            models.Index(fields=['modelo', 'objeto_id']),
        ]

    def __str__(self):
        return f'{self.get_acao_display()} · {self.modelo or "Sistema"} · {self.data_criacao:%d/%m/%Y %H:%M}'
