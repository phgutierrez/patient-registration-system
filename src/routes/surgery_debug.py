"""Rotas de diagnóstico do Google Forms (somente administrador, acesso por URL).

Usam o blueprint ``surgery``: URLs e nomes de endpoint são os mesmos de antes.
"""
from flask import current_app, jsonify, request
from flask_login import login_required

from src.routes.surgery import surgery
from src.runtime_security import require_admin


@surgery.route('/surgery_requests/debug/forms-mapping', methods=['GET'])
@login_required
@require_admin
def debug_forms_mapping():
    """Rota de debug para diagnosticar problemas no mapeamento do Forms"""
    from src.services.forms_service import get_public_form_html, extract_entry_ids, get_or_refresh_mapping, get_forms_configuration
    
    # ISSUE 1 FIX: Use new configuration resolution with defaults
    try:
        form_id, view_url = get_forms_configuration()
    except ValueError as e:
        return jsonify({
            'status': 'error',
            'error': f'Forms configuration error: {str(e)}',
            'steps': []
        }), 500
        
    force_refresh = request.args.get('force', 'false').lower() == 'true'
    
    debug_info = {
        'form_id': form_id,
        'view_url': view_url,
        'force_refresh': force_refresh,
        'status': 'debug', 
        'steps': []
    }
    
    try:
        # Passo 1: Verificar se form_id está configurado
        debug_info['steps'].append({
            'step': '1. Verificar configuração',
            'form_id_configured': bool(form_id),
            'form_id': form_id[:20] + '...' if form_id and len(form_id) > 20 else form_id,
            'using_defaults': not (current_app.config.get('GOOGLE_FORMS_PUBLIC_ID') or current_app.config.get('GOOGLE_FORMS_VIEWFORM_URL'))
        })
        
        # Passo 2: Baixar HTML
        debug_info['steps'].append({'step': '2. Baixando HTML do Forms...'})
        try:
            html = get_public_form_html(form_id)
            debug_info['steps'][-1]['success'] = True
            debug_info['steps'][-1]['html_size'] = len(html)
            debug_info['steps'][-1]['html_preview'] = html[:300]
        except Exception as e:
            debug_info['steps'][-1]['success'] = False
            debug_info['steps'][-1]['error'] = str(e)
            debug_info['status'] = 'error'
            return jsonify(debug_info), 500
        
        # Passo 3: Extrair entry IDs
        debug_info['steps'].append({'step': '3. Extraindo entry IDs...'})
        mapping = extract_entry_ids(html)
        debug_info['steps'][-1]['success'] = True
        debug_info['steps'][-1]['mapping_count'] = len(mapping)
        debug_info['steps'][-1]['mapping'] = mapping
        
        # Passo 4: Tentar obter mapping com cache/refresh
        debug_info['steps'].append({'step': '4. Obtendo mapeamento (com cache)...'})
        try:
            full_mapping = get_or_refresh_mapping(form_id, force_refresh=False)
            debug_info['steps'][-1]['success'] = True
            debug_info['steps'][-1]['mapping_count'] = len(full_mapping)
            debug_info['steps'][-1]['mapping'] = full_mapping
        except Exception as e:
            debug_info['steps'][-1]['success'] = False
            debug_info['steps'][-1]['error'] = str(e)
            debug_info['steps'].append({'step': '5. Tentando com refresh forçado...'})
            try:
                full_mapping = get_or_refresh_mapping(form_id, force_refresh=True)
                debug_info['steps'][-1]['success'] = True
                debug_info['steps'][-1]['mapping'] = full_mapping
            except Exception as e2:
                debug_info['steps'][-1]['success'] = False
                debug_info['steps'][-1]['error'] = str(e2)
        
        debug_info['status'] = 'complete'
        return jsonify(debug_info)
        
    except Exception as e:
        debug_info['status'] = 'error'
        debug_info['error'] = str(e)
        return jsonify(debug_info), 500


@surgery.route('/surgery_requests/debug/forms-clear-cache', methods=['POST'])
@login_required
@require_admin
def debug_forms_clear_cache():
    """Limpar cache de mapeamento do Forms"""
    from src.services.forms_service import mapping_cache_file

    cache_file = mapping_cache_file()
    
    try:
        if cache_file.exists():
            cache_file.unlink()
            return jsonify({'ok': True, 'message': 'Cache limpo com sucesso'}), 200
        else:
            return jsonify({'ok': True, 'message': 'Cache não existia'}), 200
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@surgery.route('/surgery_requests/debug/forms-html', methods=['GET'])
@login_required
@require_admin
def debug_forms_html():
    """Salva o HTML completo do Forms para análise"""
    from src.services.forms_service import (
        get_public_form_html, get_forms_configuration, mapping_cache_file,
    )

    # ISSUE 1 FIX: Use new configuration resolution with defaults
    try:
        form_id, view_url = get_forms_configuration()
    except ValueError as e:
        return jsonify({
            'error': f'Forms configuration error: {str(e)}'
        }), 500
    
    try:
        html = get_public_form_html(form_id)
        
        # Salvar em arquivo
        html_file = mapping_cache_file().with_name('forms_debug.html')
        html_file.parent.mkdir(exist_ok=True)
        html_file.write_text(html, encoding='utf-8')
        
        # Análise rápida
        import re
        entries = re.findall(r'entry\.(\d+)', html)
        unique_entries = sorted(set(entries))
        
        return jsonify({
            'ok': True,
            'html_size': len(html),
            'html_file': str(html_file),
            'entries_found': unique_entries,
            'entry_count': len(unique_entries),
            'message': f'HTML salvo em {html_file}'
        })
        
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@surgery.route('/surgery_requests/debug/forms-analysis', methods=['GET'])
@login_required
@require_admin
def debug_forms_analysis():
    """Analisa o HTML do Forms para encontrar padrões de entrada"""
    from src.services.forms_service import get_public_form_html, get_forms_configuration
    import re
    
    # ISSUE 1 FIX: Use new configuration resolution with defaults
    try:
        form_id, view_url = get_forms_configuration()
    except ValueError as e:
        return jsonify({
            'error': f'Forms configuration error: {str(e)}'
        }), 500
    
    try:
        html = get_public_form_html(form_id)
        
        analysis = {
            'form_id': form_id,
            'html_size': len(html),
            'patterns': {}
        }
        
        # Procurar por diferentes padrões de entrada
        patterns = {
            'entry_simple': r'entry\.(\d+)(?![.\d])',  # entry.123 (não seguido por . ou dígito)
            'entry_with_suffix': r'entry\.(\d+)\.(\w+)',  # entry.123.suffix
            'input_name': r'name=["\']?([^\s"\']+)["\']?',  # name="..."
            'name_entry': r'name=["\']?(entry\.\d+[^"\']*)["\']?',  # name="entry...."
        }
        
        for pattern_name, pattern in patterns.items():
            matches = re.findall(pattern, html)
            if matches:
                if isinstance(matches[0], tuple):
                    analysis['patterns'][pattern_name] = [str(m) for m in list(set(matches))[:15]]
                else:
                    analysis['patterns'][pattern_name] = list(set(matches))[:15]
        
        # Procurar por "Datas", "Descrição", "OPME", "UTI" ou variações
        field_keywords = {
            'data': r'[Dd]ata|[Dd]ate|quando',
            'descricao': r'[Dd]escri|[Dd]etail|[Oo]bserva',
            'opme': r'[OO][Pp][Mm][Ee]|material',
            'uti': r'[Uu][Tt][Ii]|intensiv',
            'procedimento': r'[Pp]roced|[Ss]urgery|[Cc]irurg',
            'ortopedista': r'[Oo]rto|[Dd]octor|[Mm]edic'
        }
        
        analysis['field_detection'] = {}
        for field, keyword_pattern in field_keywords.items():
            if re.search(keyword_pattern, html, re.IGNORECASE):
                analysis['field_detection'][field] = 'encontrado'
        
        return jsonify(analysis)
        
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500
