from flask import Blueprint, render_template, redirect, url_for, flash, request, session
from flask_login import login_user, login_required, current_user
from sqlalchemy import text

from src.extensions import db, limiter
from src.forms.user_forms import FirstAdminForm, PasswordChangeForm
from src.models.specialty import Specialty
from src.models.user import User
from src.runtime_security import (
    require_admin,
    generate_temporary_password,
    slugify_username,
    request_is_loopback,
)
from src.services.auth_session import (
    bind_session_to_current_runtime,
    clear_authentication_session,
)

auth = Blueprint('auth', __name__)


def _get_selected_specialty():
    slug = session.get('specialty_slug')
    if slug != 'ortopedia':
        return None
    return Specialty.query.filter_by(slug='ortopedia', is_active=True).first()


def _get_specialty_users(specialty):
    return (
        User.query
        .filter_by(specialty_id=specialty.id, sync_deleted=False)
        .order_by(User.full_name.asc(), User.username.asc())
        .all()
    )


def _build_unique_username(full_name):
    base_username = slugify_username(full_name)
    if not base_username:
        return ''

    candidate = base_username
    suffix = 2
    while User.query.filter_by(username=candidate).first():
        candidate = f'{base_username}{suffix}'
        suffix += 1
    return candidate


@auth.route('/login', methods=['GET'])
def login():
    return redirect(url_for('auth.select_user'))


@auth.route('/', methods=['GET', 'POST'])
@limiter.limit('10 per minute', methods=['POST'])
def select_user():
    """Fluxo de entrada: especialidade -> solicitante -> senha."""
    if current_user.is_authenticated:
        if current_user.must_change_password:
            return redirect(url_for('auth.change_password'))
        return redirect(url_for('main.index'))

    specialty = _get_selected_specialty()
    if not specialty:
        session.pop('pending_user_id', None)
        specialties = Specialty.query.filter_by(slug='ortopedia', is_active=True).all()
        return render_template('select_user.html', step='specialty', specialties=specialties)

    users = _get_specialty_users(specialty)
    if User.query.filter_by(sync_deleted=False).count() == 0:
        if request_is_loopback():
            return redirect(url_for('auth.first_admin'))
        return render_template(
            'select_user.html', step='user', users=[], specialty=specialty,
            no_users=True, first_admin_remote_blocked=True,
        )
    pending_user = None
    pending_user_id = session.get('pending_user_id')
    if pending_user_id:
        pending_user = User.query.filter_by(id=pending_user_id, sync_deleted=False).first()
        if not pending_user or pending_user.specialty_id != specialty.id:
            session.pop('pending_user_id', None)
            pending_user = None

    if request.method == 'POST':
        action = request.form.get('action')

        if action == 'select_user':
            username = (request.form.get('username') or '').strip()
            user = User.query.filter_by(username=username, specialty_id=specialty.id, sync_deleted=False).first()
            if not user:
                flash('Solicitante não encontrado para a especialidade selecionada.', 'error')
            else:
                session['pending_user_id'] = user.id
                bind_session_to_current_runtime()
                session.modified = True
                return redirect(url_for('auth.select_user'))

        elif action == 'authenticate':
            if not pending_user:
                flash('Escolha o solicitante antes de informar a senha.', 'error')
                return redirect(url_for('auth.select_user'))

            password = request.form.get('password') or ''
            if not pending_user.check_password(password):
                flash('Senha inválida. Tente novamente.', 'error')
            else:
                selected_slug = session.get('specialty_slug')
                session.clear()
                if selected_slug:
                    session['specialty_slug'] = selected_slug
                session.permanent = True
                login_user(pending_user, remember=False, fresh=True)
                bind_session_to_current_runtime()
                if pending_user.is_admin:
                    from src.routes.surgery_control import preload
                    preload()

                if pending_user.must_change_password:
                    flash('Antes de continuar, defina uma nova senha.', 'warning')
                    return redirect(url_for('auth.change_password'))

                flash(f'Bem-vindo, {pending_user.full_name}!', 'success')
                return redirect(url_for('main.index'))

        elif action == 'back_to_users':
            session.pop('pending_user_id', None)
            return redirect(url_for('auth.select_user'))

    step = 'password' if pending_user else 'user'
    return render_template(
        'select_user.html',
        step=step,
        users=users,
        specialty=specialty,
        no_users=not users,
        pending_user=pending_user,
    )


@auth.route('/primeiro-acesso', methods=['GET', 'POST'])
@limiter.limit('5 per minute', methods=['POST'])
def first_admin():
    """Assistente único e local para destravar uma instalação vazia."""
    if User.query.filter_by(sync_deleted=False).count() != 0:
        flash('O primeiro acesso já foi concluído.', 'info')
        return redirect(url_for('auth.select_user'))
    from src.sync import sync_service
    runtime = sync_service.runtime
    if runtime and runtime.enabled and not runtime.initial_device:
        return render_template(
            'error.html', title='Configuração na estação inicial necessária',
            message=(
                'Somente a primeira estação pareada pode criar o primeiro '
                'administrador. Sincronize esta estação ou conclua o cadastro '
                'no computador que iniciou a implantação.'
            ),
        ), 403
    if not request_is_loopback():        return render_template(
            'error.html', title='Configuração local necessária',
            message='Crie o primeiro administrador acessando o sistema no próprio servidor.'
        ), 403

    specialty = Specialty.query.filter_by(slug='ortopedia', is_active=True).first()
    if specialty is None:
        flash('A especialidade Ortopedia ainda não foi inicializada. Execute setup_windows.bat.', 'error')
        return redirect(url_for('auth.select_user'))

    form = FirstAdminForm()
    if form.validate_on_submit():
        try:
            # SQLite: serializa tentativas concorrentes antes da contagem definitiva.
            db.session.rollback()
            db.session.execute(text('BEGIN IMMEDIATE'))
            if User.query.filter_by(sync_deleted=False).count() != 0:
                db.session.rollback()
                flash('Outro administrador concluiu o primeiro acesso.', 'warning')
                return redirect(url_for('auth.select_user'))
            username = form.username.data.strip().lower()
            if User.query.filter_by(username=username).first():
                flash('Esse nome de usuário já está em uso.', 'error')
            else:
                user = User(
                    username=username,
                    password=form.password.data,
                    full_name=form.full_name.data.strip(),
                    role='admin',
                    specialty_id=specialty.id,
                    must_change_password=False,
                )
                db.session.add(user)
                db.session.commit()
                session.clear()
                session['specialty_slug'] = 'ortopedia'
                session.permanent = True
                login_user(user, remember=False, fresh=True)
                bind_session_to_current_runtime()
                flash('Administrador criado com sucesso.', 'success')
                return redirect(url_for('main.index'))
        except Exception:
            db.session.rollback()
            flash('Não foi possível criar o administrador. Tente novamente.', 'error')

    return render_template('auth/first_admin.html', form=form)


@auth.route('/set-specialty', methods=['POST'])
def set_specialty_pre_login():
    """Grava especialidade na sessão antes do login e redireciona para seleção de solicitante."""
    slug = request.form.get('specialty_slug', '').strip()
    sp = Specialty.query.filter_by(slug='ortopedia', is_active=True).first() if slug == 'ortopedia' else None
    if not sp:
        flash('Especialidade inválida.', 'error')
        return redirect(url_for('auth.select_user'))
    session.clear()
    session['specialty_slug'] = slug
    return redirect(url_for('auth.select_user'))


@auth.route('/change-password', methods=['GET', 'POST'])
@login_required
@limiter.limit('10 per hour', methods=['POST'])
def change_password():
    form = PasswordChangeForm()

    if form.validate_on_submit():
        if not current_user.check_password(form.current_password.data):
            flash('A senha atual informada está incorreta.', 'error')
        else:
            current_user.set_password(form.new_password.data)
            current_user.must_change_password = False
            db.session.commit()
            flash('Senha atualizada com sucesso.', 'success')
            return redirect(url_for('main.index'))

    return render_template('auth/change_password.html', form=form)


@auth.route('/logout')
@login_required
def logout():
    clear_authentication_session(preserve_specialty=True)
    flash('Você saiu do sistema.', 'success')
    return redirect(url_for('auth.select_user'))


@auth.route('/register_user', methods=['GET', 'POST'])
@login_required
@require_admin
def register_user():
    """Página de gerenciamento de usuários."""
    if request.method == 'POST' and request.form.get('action') == 'add_user':
        full_name = (request.form.get('full_name') or '').strip()
        cns = (request.form.get('cns') or '').strip() or None
        crm = (request.form.get('crm') or '').strip() or None
        role = (request.form.get('role') or 'solicitante').strip().lower()
        specialty_id = request.form.get('specialty_id') or None
        specialty_id = int(specialty_id) if specialty_id else None

        username = _build_unique_username(full_name)
        if not full_name or not username:
            flash('Informe um nome completo válido para criar o solicitante.', 'error')
        else:
            try:
                temporary_password = generate_temporary_password()
                user = User(
                    username=username,
                    password=temporary_password,
                    full_name=full_name,
                    cns=cns,
                    crm=crm,
                    role='admin' if role == 'admin' else 'solicitante',
                    specialty_id=specialty_id,
                    must_change_password=True,
                )
                db.session.add(user)
                db.session.commit()
                flash(
                    f'Usuário {full_name} criado com sucesso. Usuário: {username} | senha temporária: {temporary_password}',
                    'success',
                )
                return redirect(url_for('auth.register_user'))
            except Exception as e:
                db.session.rollback()
                flash('Erro ao criar usuário. Verifique se CNS/CRM/usuário já existem.', 'error')

    if request.method == 'POST' and request.form.get('action') == 'edit_user':
        user_id = request.form.get('user_id')
        user = User.query.filter_by(id=user_id, sync_deleted=False).first()

        if user:
            try:
                user.full_name = (request.form.get('full_name') or '').strip()
                user.cns = (request.form.get('cns') or '').strip() or None
                user.crm = (request.form.get('crm') or '').strip() or None
                sid = request.form.get('specialty_id') or None
                user.specialty_id = int(sid) if sid else None
                role = (request.form.get('role') or user.role).strip().lower()
                user.role = 'admin' if role == 'admin' else 'solicitante'
                db.session.commit()
                flash(f'Usuário {user.full_name} atualizado com sucesso!', 'success')
            except Exception:
                db.session.rollback()
                flash('Erro ao atualizar usuário.', 'error')
        else:
            flash('Usuário não encontrado', 'error')

        return redirect(url_for('auth.register_user'))

    if request.method == 'POST' and request.form.get('action') == 'reset_password':
        user_id = request.form.get('user_id')
        user = User.query.filter_by(id=user_id, sync_deleted=False).first()
        if not user:
            flash('Usuário não encontrado.', 'error')
        else:
            new_password = generate_temporary_password()
            user.set_password(new_password)
            user.must_change_password = True
            db.session.commit()
            flash(
                f'Senha temporária redefinida para {user.full_name}: {new_password}',
                'warning',
            )
        return redirect(url_for('auth.register_user'))

    if request.method == 'POST' and request.form.get('action') == 'delete_user':
        user_id = request.form.get('user_id')
        user = User.query.filter_by(id=user_id, sync_deleted=False).first()

        if user:
            if user.id == current_user.id:
                flash('Você não pode remover o próprio usuário autenticado.', 'error')
            else:
                try:
                    full_name = user.full_name
                    db.session.delete(user)
                    db.session.commit()
                    flash(f'Usuário {full_name} deletado com sucesso!', 'success')
                except Exception:
                    db.session.rollback()
                    flash('Erro ao deletar usuário.', 'error')
        else:
            flash('Usuário não encontrado', 'error')

        return redirect(url_for('auth.register_user'))

    users = User.query.filter_by(sync_deleted=False).order_by(User.role.desc(), User.full_name.asc()).all()
    specialties = Specialty.query.filter_by(slug='ortopedia', is_active=True).all()
    return render_template('user_registration.html', users=users, specialties=specialties)
