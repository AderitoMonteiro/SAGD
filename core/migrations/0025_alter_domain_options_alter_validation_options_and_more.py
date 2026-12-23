import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

def forwards(apps, schema_editor):
    db = schema_editor.connection.alias
    Domain = apps.get_model('core', 'Domain')
    domains = Domain._base_manager.using(db)

    def ensure(category, code, active_id):
        item = domains.filter(category=category, code=code).first()
        if item:
            return item
        labels = {('record', 'active'): ('Ativo', 'Registo dispon\u00edvel no sistema'), ('record', 'inactive'): ('Inativo', 'Registo eliminado logicamente'), ('cycle', 'active'): ('Em andamento', 'Ciclo em andamento'), ('cycle', 'planned'): ('Planejado', 'Ciclo planeado'), ('cycle', 'closed'): ('Encerrado', 'Ciclo encerrado'), ('objective', 'draft'): ('Rascunho', 'Objetivo em prepara\u00e7\u00e3o'), ('objective', 'active'): ('Em andamento', 'Objetivo em andamento'), ('objective', 'completed'): ('Conclu\u00eddo', 'Objetivo conclu\u00eddo'), ('evaluation', 'pending'): ('Pendente', 'Avalia\u00e7\u00e3o pendente'), ('evaluation', 'draft'): ('Em preenchimento', 'Avalia\u00e7\u00e3o em preenchimento'), ('evaluation', 'submitted'): ('Enviada', 'Avalia\u00e7\u00e3o enviada'), ('evaluation', 'validated'): ('Validada', 'Avalia\u00e7\u00e3o validada'), ('validation', 'pending'): ('Pendente', 'Valida\u00e7\u00e3o pendente'), ('validation', 'approved'): ('Aprovada', 'Valida\u00e7\u00e3o aprovada'), ('validation', 'returned'): ('Devolvida', 'Valida\u00e7\u00e3o devolvida'), ('department_approval', 'pending_approval'): ('Por aprovar', 'Objetivo departamental por aprovar'), ('department_approval', 'approved'): ('Aprovado', 'Objetivo departamental aprovado'), ('department_approval', 'rejected'): ('Rejeitado', 'Objetivo departamental rejeitado')}
        description, details = labels.get((category, code), (code.replace('_', ' ').capitalize(), category))
        numeric_type = 2 if code in {'closed', 'completed', 'rejected', 'inactive', 'returned'} else 1
        return domains.create(category=category, code=code, description=description, domain_description=details, type=numeric_type, is_active=True, record_domain_id=active_id)
    for item in domains.all():
        if item.category is not None and item.code is not None:
            continue
        label = (item.description or '').strip().casefold()
        details = (item.domain_description or '').strip().casefold()
        if 'pendente_aprovacao' in details and ('aprov' in label or 'rejeit' in label):
            item.category = 'department_approval'
            item.code = 'rejected' if 'rejeit' in label else 'approved'
        else:
            item.category = 'legacy'
            item.code = f'legacy_{item.pk}'
        item.save(update_fields=['category', 'code'])
    active = domains.filter(category='record', code='active').first()
    if not active:
        active = domains.create(category='record', code='active', description='Ativo', domain_description='Registo dispon\u00edvel no sistema', type=1, is_active=True)
        domains.filter(pk=active.pk).update(record_domain_id=active.pk)
    inactive = domains.filter(category='record', code='inactive').first()
    if not inactive:
        inactive = domains.create(category='record', code='inactive', description='Inativo', domain_description='Registo eliminado logicamente', type=2, is_active=True, record_domain_id=active.pk)
    for item in domains.all():
        if item.pk not in {active.pk, inactive.pk}:
            domains.filter(pk=item.pk).update(record_domain_id=active.pk if item.is_active else inactive.pk)
    for model_name, category, default_code in [('Cycle', 'cycle', 'active'), ('Evaluation', 'evaluation', 'pending'), ('Objective', 'objective', 'draft'), ('Validation', 'validation', 'pending'), ('InstitutionalObjective', 'objective', 'active'), ('DepartmentObjective', 'objective', 'active'), ('IndividualObjective', 'objective', 'draft')]:
        Model = apps.get_model('core', model_name)
        manager = Model._base_manager.using(db)
        for row in manager.all().values('id', 'status', 'is_active'):
            code = row.get('status') or default_code
            state = ensure(category, code, active.pk)
            record_state = active.pk if row['is_active'] else inactive.pk
            manager.filter(pk=row['id']).update(domain_id=state.pk, record_domain_id=record_state)
    Approval = apps.get_model('core', 'AprovacaoTarefa')
    for row in Approval._base_manager.using(db).all().values('id', 'domain_id', 'is_active'):
        old_state = domains.filter(pk=row['domain_id']).first() if row['domain_id'] else None
        label = (old_state.description or '').casefold() if old_state else ''
        code = 'approved' if 'aprov' in label and 'rejeit' not in label else 'rejected' if 'rejeit' in label else 'pending_approval'
        state = ensure('department_approval', code, active.pk)
        record_state = active.pk if row['is_active'] else inactive.pk
        Approval._base_manager.using(db).filter(pk=row['id']).update(domain_id=state.pk, record_domain_id=record_state)
    for model_name in ['Department', 'UserDepartment', 'FollowUp', 'RegistoOcorrencia']:
        Model = apps.get_model('core', model_name)
        manager = Model._base_manager.using(db)
        for row in manager.all().values('id', 'is_active'):
            record_state = active.pk if row['is_active'] else inactive.pk
            manager.filter(pk=row['id']).update(record_domain_id=record_state)

def backwards(apps, schema_editor):
    db = schema_editor.connection.alias
    Domain = apps.get_model('core', 'Domain')
    domains = Domain._base_manager.using(db)
    models_by_category = {'Cycle': 'cycle', 'Evaluation': 'evaluation', 'Objective': 'objective', 'Validation': 'validation', 'InstitutionalObjective': 'objective', 'DepartmentObjective': 'objective', 'IndividualObjective': 'objective'}
    for model_name, category in models_by_category.items():
        Model = apps.get_model('core', model_name)
        manager = Model._base_manager.using(db)
        for row in manager.all().values('id', 'domain_id', 'record_domain_id'):
            state = domains.filter(pk=row['domain_id']).first() if row['domain_id'] else None
            availability = domains.filter(pk=row['record_domain_id']).first() if row['record_domain_id'] else None
            if state and state.category == category:
                manager.filter(pk=row['id']).update(status=state.code)
            manager.filter(pk=row['id']).update(is_active=bool(availability and availability.code == 'active'))
    for model_name in ['AprovacaoTarefa', 'Department', 'UserDepartment', 'FollowUp', 'RegistoOcorrencia']:
        Model = apps.get_model('core', model_name)
        manager = Model._base_manager.using(db)
        for row in manager.all().values('id', 'record_domain_id'):
            availability = domains.filter(pk=row['record_domain_id']).first() if row['record_domain_id'] else None
            manager.filter(pk=row['id']).update(is_active=bool(availability and availability.code == 'active'))
    for state in domains.all():
        if state.category == 'department_approval':
            value = 2 if state.code == 'rejected' else 1
        elif state.category == 'cycle':
            value = 2 if state.code == 'closed' else 1
        elif state.category == 'objective':
            value = 2 if state.code == 'completed' else 1
        elif state.category == 'record':
            value = 2 if state.code == 'inactive' else 1
        else:
            value = 1
        domains.filter(pk=state.pk).update(type=value)

class Migration(migrations.Migration):
    dependencies = [('core', '0024_systemnotificationread'), migrations.swappable_dependency(settings.AUTH_USER_MODEL)]
    operations = [migrations.AlterModelOptions(name='domain', options={'ordering': ['category', 'description'], 'verbose_name': 'domínio', 'verbose_name_plural': 'domínios'}), migrations.AlterModelOptions(name='validation', options={'ordering': ['domain__code', 'role'], 'verbose_name': 'validação', 'verbose_name_plural': 'validações'}), migrations.AddField(model_name='aprovacaotarefa', name='record_domain', field=models.ForeignKey(blank=True, db_column='record_domain_id', null=True, on_delete=django.db.models.deletion.PROTECT, related_name='%(app_label)s_%(class)s_records', to='core.domain', verbose_name='estado do registo')), migrations.AddField(model_name='cycle', name='record_domain', field=models.ForeignKey(blank=True, db_column='record_domain_id', null=True, on_delete=django.db.models.deletion.PROTECT, related_name='%(app_label)s_%(class)s_records', to='core.domain', verbose_name='estado do registo')), migrations.AddField(model_name='department', name='record_domain', field=models.ForeignKey(blank=True, db_column='record_domain_id', null=True, on_delete=django.db.models.deletion.PROTECT, related_name='%(app_label)s_%(class)s_records', to='core.domain', verbose_name='estado do registo')), migrations.AddField(model_name='departmentobjective', name='record_domain', field=models.ForeignKey(blank=True, db_column='record_domain_id', null=True, on_delete=django.db.models.deletion.PROTECT, related_name='%(app_label)s_%(class)s_records', to='core.domain', verbose_name='estado do registo')), migrations.AddField(model_name='domain', name='category', field=models.CharField(blank=True, max_length=40, null=True, verbose_name='categoria')), migrations.AddField(model_name='domain', name='code', field=models.CharField(blank=True, max_length=40, null=True, verbose_name='código')), migrations.AddField(model_name='domain', name='record_domain', field=models.ForeignKey(blank=True, db_column='record_domain_id', null=True, on_delete=django.db.models.deletion.PROTECT, related_name='%(app_label)s_%(class)s_records', to='core.domain', verbose_name='estado do registo')), migrations.AddField(model_name='evaluation', name='domain', field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='evaluations', to='core.domain', verbose_name='estado')), migrations.AddField(model_name='evaluation', name='record_domain', field=models.ForeignKey(blank=True, db_column='record_domain_id', null=True, on_delete=django.db.models.deletion.PROTECT, related_name='%(app_label)s_%(class)s_records', to='core.domain', verbose_name='estado do registo')), migrations.AddField(model_name='followup', name='record_domain', field=models.ForeignKey(blank=True, db_column='record_domain_id', null=True, on_delete=django.db.models.deletion.PROTECT, related_name='%(app_label)s_%(class)s_records', to='core.domain', verbose_name='estado do registo')), migrations.AddField(model_name='individualobjective', name='record_domain', field=models.ForeignKey(blank=True, db_column='record_domain_id', null=True, on_delete=django.db.models.deletion.PROTECT, related_name='%(app_label)s_%(class)s_records', to='core.domain', verbose_name='estado do registo')), migrations.AddField(model_name='institutionalobjective', name='record_domain', field=models.ForeignKey(blank=True, db_column='record_domain_id', null=True, on_delete=django.db.models.deletion.PROTECT, related_name='%(app_label)s_%(class)s_records', to='core.domain', verbose_name='estado do registo')), migrations.AddField(model_name='objective', name='domain', field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='legacy_objectives', to='core.domain', verbose_name='estado')), migrations.AddField(model_name='objective', name='record_domain', field=models.ForeignKey(blank=True, db_column='record_domain_id', null=True, on_delete=django.db.models.deletion.PROTECT, related_name='%(app_label)s_%(class)s_records', to='core.domain', verbose_name='estado do registo')), migrations.AddField(model_name='registoocorrencia', name='record_domain', field=models.ForeignKey(blank=True, db_column='record_domain_id', null=True, on_delete=django.db.models.deletion.PROTECT, related_name='%(app_label)s_%(class)s_records', to='core.domain', verbose_name='estado do registo')), migrations.AddField(model_name='userdepartment', name='record_domain', field=models.ForeignKey(blank=True, db_column='record_domain_id', null=True, on_delete=django.db.models.deletion.PROTECT, related_name='%(app_label)s_%(class)s_records', to='core.domain', verbose_name='estado do registo')), migrations.AddField(model_name='validation', name='domain', field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='validations', to='core.domain', verbose_name='estado')), migrations.AddField(model_name='validation', name='record_domain', field=models.ForeignKey(blank=True, db_column='record_domain_id', null=True, on_delete=django.db.models.deletion.PROTECT, related_name='%(app_label)s_%(class)s_records', to='core.domain', verbose_name='estado do registo')), migrations.RunPython(forwards, backwards), migrations.RemoveField(model_name='aprovacaotarefa', name='is_active'), migrations.RemoveField(model_name='cycle', name='is_active'), migrations.RemoveField(model_name='cycle', name='status'), migrations.RemoveField(model_name='department', name='is_active'), migrations.RemoveField(model_name='departmentobjective', name='is_active'), migrations.RemoveField(model_name='departmentobjective', name='status'), migrations.RemoveField(model_name='domain', name='is_active'), migrations.RemoveField(model_name='domain', name='type'), migrations.RemoveField(model_name='evaluation', name='is_active'), migrations.RemoveField(model_name='evaluation', name='status'), migrations.RemoveField(model_name='followup', name='is_active'), migrations.RemoveField(model_name='individualobjective', name='is_active'), migrations.RemoveField(model_name='individualobjective', name='status'), migrations.RemoveField(model_name='institutionalobjective', name='is_active'), migrations.RemoveField(model_name='institutionalobjective', name='status'), migrations.RemoveField(model_name='objective', name='is_active'), migrations.RemoveField(model_name='objective', name='status'), migrations.RemoveField(model_name='registoocorrencia', name='is_active'), migrations.RemoveField(model_name='userdepartment', name='is_active'), migrations.RemoveField(model_name='validation', name='is_active'), migrations.RemoveField(model_name='validation', name='status'), migrations.AlterField(model_name='aprovacaotarefa', name='domain', field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='aprovacoes_tarefas', to='core.domain', verbose_name='estado da aprovação')), migrations.AlterField(model_name='cycle', name='domain', field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='cycles', to='core.domain', verbose_name='estado')), migrations.AlterField(model_name='departmentobjective', name='domain', field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='department_objectives', to='core.domain', verbose_name='estado')), migrations.AlterField(model_name='individualobjective', name='domain', field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='individual_objectives', to='core.domain', verbose_name='estado')), migrations.AlterField(model_name='institutionalobjective', name='domain', field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='institutional_objectives', to='core.domain', verbose_name='estado')), migrations.AddConstraint(model_name='domain', constraint=models.UniqueConstraint(fields=('category', 'code'), name='uniq_domain_category_code'))]
