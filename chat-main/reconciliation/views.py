from django.utils.http import urlencode
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.http import JsonResponse
from django.urls import reverse
from pathlib import Path
from decimal import Decimal
from django.db.models import Sum
import requests
from django.conf import settings

from .forms import RemittanceUploadForm, ProcedurePriceForm, AdvancedSearchForm
from .models import RemittanceHeader, ProcedurePrice, PriceCatalog
from django.core.paginator import Paginator
from django.db.models import Q
from django.contrib import messages
from django.db import transaction
from .services import import_hospital_pdf, parse_pdf


def call_gemini_api(message):
    """
    Chama a API do Google Gemini diretamente via REST.
    Função movida do módulo chatbot para manter funcionalidade de IA no reconciliation.
    """
    try:
        api_key = settings.GOOGLE_AI_API_KEY
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
        
        headers = {
            'Content-Type': 'application/json',
        }
        
        data = {
            "contents": [
                {
                    "parts": [
                        {
                            "text": message
                        }
                    ]
                }
            ]
        }
        
        response = requests.post(url, headers=headers, json=data, timeout=30)
        
        if response.status_code == 200:
            result = response.json()
            if 'candidates' in result and len(result['candidates']) > 0:
                content = result['candidates'][0]['content']['parts'][0]['text']
                return content
            else:
                return None
        else:
            print(f"Erro na API Gemini: {response.status_code} - {response.text}")
            return None
            
    except Exception as e:
        print(f"Erro ao chamar API Gemini: {e}")
        return None

def _norm_digits(s: str) -> str:
    return ''.join(ch for ch in str(s or '') if ch.isdigit())

def _norm_text(s: str) -> str:
    return ' '.join(str(s or '').strip().split()).lower()

def _norm_categoria(s: str) -> str:
    txt = (s or '').strip().upper()
    if 'ENF' in txt:
        return 'Enfermaria'
    if 'APT' in txt:
        return 'Apartamento'
    # Title-case default to improve matching
    return (s or '').strip()

@login_required
def reconcile_prices(request):
    """Reconcile remittance items with latest price catalog by (codigo, convenio, categoria).

    Expects POST with ids: comma-separated RemittanceHeader IDs.
    Returns JSON with rows and summary.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Método não permitido'}, status=405)

    ids_csv = request.POST.get('ids', '').strip()
    if not ids_csv:
        return JsonResponse({'error': 'IDs ausentes'}, status=400)
    try:
        ids = [int(x) for x in ids_csv.split(',') if x.strip()]
    except ValueError:
        return JsonResponse({'error': 'IDs inválidos'}, status=400)
    headers = list(RemittanceHeader.objects.filter(id__in=ids).prefetch_related('items'))
    if not headers:
        return JsonResponse({'error': 'Nenhum demonstrativo encontrado'}, status=404)

    latest_catalog = PriceCatalog.objects.order_by('-id').first()
    if not latest_catalog:
        return JsonResponse({'error': 'Catálogo de preços não encontrado'}, status=404)

    # Build price lookup dictionary: key = (codigo_digits, convenio_norm, categoria_norm)
    price_map = {}
    for pr in ProcedurePrice.objects.filter(catalog=latest_catalog).only('id', 'codigo', 'convenio', 'categoria', 'preco_referencia'):
        key = (_norm_digits(pr.codigo), _norm_text(pr.convenio), _norm_categoria(pr.categoria))
        # store tuple (price_id, ref_value); keep the lowest reference price if duplicates
        current = price_map.get(key)
        if current is None:
            price_map[key] = (pr.id, pr.preco_referencia)
        else:
            _, curr_ref = current
            if pr.preco_referencia is not None and (curr_ref is None or pr.preco_referencia < curr_ref):
                price_map[key] = (pr.id, pr.preco_referencia)

    rows = []
    zero = Decimal('0.00')
    total = 0
    matched = 0
    diff = 0
    missing = 0
    diff_value_abs_total = Decimal('0.00')
    missing_produced_total = Decimal('0.00')
    for h in headers:
        for it in h.items.all():
            total += 1
            codigo = _norm_digits(it.codigo)
            convenio = _norm_text(it.convenio)
            categoria = _norm_categoria(it.categoria)
            qty = it.quantidade or Decimal('1')
            produzido = it.valor_produzido or zero
            ref_entry = price_map.get((codigo, convenio, categoria))
            price_id = None
            ref = None
            if ref_entry is not None:
                price_id, ref = ref_entry
            status = 'sem-preco'
            ref_total = None
            diff_total = None
            if ref is not None:
                matched += 1
                ref_total = (ref or zero) * (qty or Decimal('1'))
                diff_total = (produzido or zero) - ref_total
                # Consider diferença relevante quando valor absoluto > 0.01
                if diff_total.copy_abs() > Decimal('0.01'):
                    status = 'diferenca'
                    diff += 1
                    diff_value_abs_total += diff_total.copy_abs()
                else:
                    status = 'ok'
            else:
                missing += 1
                # acumula produzido dos itens sem preço
                if produzido is not None:
                    missing_produced_total += (produzido or zero)

            rows.append({
                'atendimento': it.atendimento or '',
                'data': it.data or '',
                'paciente': it.paciente or '',
                'convenio': it.convenio or '',
                'categoria': categoria or (it.categoria or ''),
                'codigo': it.codigo or '',
                'qtd': str(qty) if qty is not None else '',
                'produzido': str(produzido or zero),
                'price_id': price_id,
                'ref_unit': str(ref) if ref is not None else None,
                'ref_total': str(ref_total) if ref_total is not None else None,
                'diff_total': str(diff_total) if diff_total is not None else None,
                'status': status,
            })

    return JsonResponse({
        'summary': {
            'total': total,
            'matched': matched,
            'diff': diff,
            'missing': missing,
            'catalog': str(latest_catalog),
            'diff_value_abs': str(diff_value_abs_total),
            'missing_produced': str(missing_produced_total),
        },
        'rows': rows,
    })
def consolidated_dashboard(request):
    """Render the consolidated dashboard for given RemittanceHeader IDs (from query param 'ids')."""
    ids_csv = request.GET.get('ids', '').strip()
    if not ids_csv:
        # fallback: show upload page
        from django.shortcuts import redirect
        return redirect('upload_remittance')
    try:
        ids = [int(x) for x in ids_csv.split(',') if x.strip()]
    except ValueError:
        from django.shortcuts import redirect
        return redirect('upload_remittance')
    if not ids:
        from django.shortcuts import redirect
        return redirect('upload_remittance')
    headers = list(RemittanceHeader.objects.filter(id__in=ids).prefetch_related('items').order_by('id'))
    if not headers:
        from django.shortcuts import redirect
        return redirect('upload_remittance')
    # Replicate context from upload_remittance (consolidated render)
    entries = []
    zero = Decimal('0.00')
    for h in headers:
        items_qs = h.items.all()
        agg = items_qs.aggregate(
            total_qtd=Sum('quantidade'),
            total_bruto=Sum('valor_produzido'),
            total_imposto=Sum('imposto'),
            total_liquido=Sum('valor_liquido'),
        )
        total_bruto = agg['total_bruto'] or zero
        total_imposto = agg['total_imposto'] or zero
        total_liquido_informado = agg['total_liquido'] or zero
        liquido_calculado = (total_bruto or zero) - (total_imposto or zero)
        diferenca = total_liquido_informado - liquido_calculado
        taxa_media_impostos = (total_imposto / total_bruto * Decimal('100')) if total_bruto and total_bruto != zero else None
        percent_diferenca = (diferenca / liquido_calculado * Decimal('100')) if liquido_calculado and liquido_calculado != zero else None
        from collections import defaultdict
        profit_by_proc: dict[str, Decimal] = defaultdict(lambda: zero)
        profit_by_conv: dict[str, Decimal] = defaultdict(lambda: zero)
        tax_by_conv: dict[str, Decimal] = defaultdict(lambda: zero)
        for it in items_qs:
            vp = it.valor_produzido or zero
            imp = it.imposto or zero
            liq = it.valor_liquido if it.valor_liquido is not None else (vp - imp)
            profit_by_proc[it.procedimento or '(sem procedimento)'] += (liq or zero)
            conv = it.convenio or '(sem convênio)'
            profit_by_conv[conv] += (liq or zero)
            tax_by_conv[conv] += (imp or zero)
        top_proc_name, top_proc_value = (None, zero)
        if profit_by_proc:
            top_proc_name, top_proc_value = max(profit_by_proc.items(), key=lambda kv: kv[1])
        top_conv_name, top_conv_value = (None, zero)
        if profit_by_conv:
            top_conv_name, top_conv_value = max(profit_by_conv.items(), key=lambda kv: kv[1])
        alerts = []
        tolerance = Decimal('0.10')
        for conv, lucro in profit_by_conv.items():
            imp = tax_by_conv.get(conv, zero)
            if imp == zero and lucro == zero:
                continue
            if lucro < imp:
                alerts.append({
                    'tipo': 'lucro_menor_que_imposto',
                    'convenio': conv,
                    'lucro': lucro,
                    'imposto': imp,
                    'diferenca': lucro - imp,
                    'percent': ((lucro - imp) / imp * Decimal('100')) if imp != zero else None,
                })
            else:
                diff = abs(lucro - imp)
                if imp != zero and (diff <= (imp * tolerance)):
                    signed_diff = lucro - imp
                    alerts.append({
                        'tipo': 'lucro_quase_igual_imposto',
                        'convenio': conv,
                        'lucro': lucro,
                        'imposto': imp,
                        'diferenca': signed_diff,
                        'percent': (signed_diff / imp * Decimal('100')) if imp != zero else None,
                    })
        worst_conv_name, worst_conv_pct = None, None
        worst_conv_lucro, worst_conv_imposto = zero, zero
        percents = []
        for conv, lucro in profit_by_conv.items():
            imp = tax_by_conv.get(conv, zero)
            if lucro == zero:
                continue
            pct = (imp / lucro * Decimal('100')) if lucro != zero else None
            if pct is not None:
                percents.append((conv, pct, lucro, imp))
        if percents:
            worst_conv_name, worst_conv_pct, worst_conv_lucro, worst_conv_imposto = max(percents, key=lambda x: x[1])
        summary = {
            'count': items_qs.count(),
            'total_qtd': agg['total_qtd'] or zero,
            'bruto': total_bruto,
            'impostos': total_imposto,
            'liquido_calculado': liquido_calculado,
            'liquido_informado': total_liquido_informado,
            'diferenca': diferenca,
            'taxa_media_impostos': taxa_media_impostos,
            'percent_diferenca': percent_diferenca,
            'top_procedimento_nome': top_proc_name,
            'top_procedimento_valor': top_proc_value,
            'top_convenio_nome': top_conv_name,
            'top_convenio_valor': top_conv_value,
            'alerts': alerts,
            'worst_convenio_nome': worst_conv_name,
            'worst_convenio_percent': worst_conv_pct,
            'worst_convenio_lucro': worst_conv_lucro,
            'worst_convenio_imposto': worst_conv_imposto,
        }
        entries.append({'header': h, 'summary': summary, 'items': items_qs})
    # Consolidado geral
    total_count = 0
    total_qtd = Decimal('0')
    total_bruto_all = zero
    total_imposto_all = zero
    total_liquido_info_all = zero
    from collections import defaultdict
    profit_by_proc_all: dict[str, Decimal] = defaultdict(lambda: zero)
    profit_by_conv_all: dict[str, Decimal] = defaultdict(lambda: zero)
    tax_by_conv_all: dict[str, Decimal] = defaultdict(lambda: zero)
    for e in entries:
        for it in e['items']:
            total_count += 1
            total_qtd += (it.quantidade or Decimal('0'))
            vp = it.valor_produzido or zero
            imp = it.imposto or zero
            total_bruto_all += vp
            total_imposto_all += imp
            liq_info = it.valor_liquido
            if liq_info is not None:
                total_liquido_info_all += liq_info
            liq = liq_info if liq_info is not None else (vp - imp)
            proc = it.procedimento or '(sem procedimento)'
            conv = it.convenio or '(sem convênio)'
            profit_by_proc_all[proc] += (liq or zero)
            profit_by_conv_all[conv] += (liq or zero)
            tax_by_conv_all[conv] += (imp or zero)
    liquido_calc_all = total_bruto_all - total_imposto_all
    diferenca_all = total_liquido_info_all - liquido_calc_all
    taxa_media_imp_all = (total_imposto_all / total_bruto_all * Decimal('100')) if total_bruto_all and total_bruto_all != zero else None
    percent_dif_all = (diferenca_all / liquido_calc_all * Decimal('100')) if liquido_calc_all and liquido_calc_all != zero else None
    top_proc_name, top_proc_value = (None, zero)
    if profit_by_proc_all:
        top_proc_name, top_proc_value = max(profit_by_proc_all.items(), key=lambda kv: kv[1])
    top_conv_name, top_conv_value = (None, zero)
    if profit_by_conv_all:
        top_conv_name, top_conv_value = max(profit_by_conv_all.items(), key=lambda kv: kv[1])
    worst_conv_name, worst_conv_pct = None, None
    worst_conv_lucro, worst_conv_imposto = zero, zero
    percents = []
    for conv, lucro in profit_by_conv_all.items():
        imp = tax_by_conv_all.get(conv, zero)
        if lucro == zero:
            continue
        pct = (imp / lucro * Decimal('100')) if lucro != zero else None
        if pct is not None:
            percents.append((conv, pct, lucro, imp))
        if percents:
            worst_conv_name, worst_conv_pct, worst_conv_lucro, worst_conv_imposto = max(percents, key=lambda x: x[1])
        summary_all = {
            'count': total_count,
            'total_qtd': total_qtd,
            'bruto': total_bruto_all,
            'impostos': total_imposto_all,
            'liquido_calculado': liquido_calc_all,
            'liquido_informado': total_liquido_info_all,
            'diferenca': diferenca_all,
            'taxa_media_impostos': taxa_media_imp_all,
            'percent_diferenca': percent_dif_all,
            'top_procedimento_nome': top_proc_name,
            'top_procedimento_valor': top_proc_value,
            'top_convenio_nome': top_conv_name,
            'top_convenio_valor': top_conv_value,
            'worst_convenio_nome': worst_conv_name,
            'worst_convenio_percent': worst_conv_pct,
            'worst_convenio_lucro': worst_conv_lucro,
            'worst_convenio_imposto': worst_conv_imposto,
        }
    # Use first header for repasse_numero, terceiro_nome, competencia, cnpj, previsao_pagamento
    h0 = headers[0]
    return render(request, 'reconciliation/consolidated.html', {
        'entries': entries,
        'summary_all': summary_all,
        'repasse_numero': h0.repasse_numero,
        'terceiro_nome': h0.terceiro_nome,
        'competencia': h0.competencia,
        'cnpj': h0.cnpj,
        'previsao_pagamento': h0.previsao_pagamento,
        'header_ids': [h.id for h in headers],
    })
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.http import JsonResponse
from django.urls import reverse
from pathlib import Path
from decimal import Decimal
from django.db.models import Sum

from .forms import RemittanceUploadForm, ProcedurePriceForm
from .models import RemittanceHeader, ProcedurePrice, PriceCatalog
from django.core.paginator import Paginator
from django.db.models import Q
from django.contrib import messages
from django.db import transaction
from .services import import_hospital_pdf, parse_pdf


@login_required
def upload_remittance(request):
    if request.method == 'POST':
        form = RemittanceUploadForm(request.POST, request.FILES)
        if form.is_valid():
            f = form.cleaned_data['pdf']
            # Garantir caminho físico mesmo para InMemoryUploadedFile
            import os
            import tempfile
            created_temp = False
            if hasattr(f, 'temporary_file_path'):
                tmp_path = f.temporary_file_path()
            else:
                with tempfile.NamedTemporaryFile(delete=False, suffix='.pdf') as tmp:
                    for chunk in f.chunks():
                        tmp.write(chunk)
                    tmp_path = tmp.name
                    created_temp = True
            try:
                # Primeiro, extrair o header para verificar o número de repasse
                from .services import parse_pdf
                pdfp = Path(tmp_path)
                header, _ = parse_pdf(pdfp)
                
                # Validar se o número de repasse já existe no sistema
                if header.repasse_numero:
                    existing_header = RemittanceHeader.objects.filter(
                        repasse_numero=header.repasse_numero
                    ).first()
                    
                    if existing_header:
                        messages.error(
                            request, 
                            f'O número de repasse "{header.repasse_numero}" já foi registrado no sistema. '
                            f'Dados já cadastrados em {existing_header.created_at.strftime("%d/%m/%Y às %H:%M")}.'
                        )
                        return redirect('upload_remittance')
                
                # Se não existe duplicação, proceder com a importação
                hdrs = import_hospital_pdf(tmp_path, file_field=f)
                # Se vários headers, informar na UI
                if not hdrs:
                    messages.error(request, 'Nenhum item detectado no PDF enviado.')
                    return redirect('upload_remittance')
                if len(hdrs) > 1:
                    # Montar entradas com resumo e itens para visualização consolidada, replicando layout do detalhe
                    from collections import defaultdict
                    entries = []
                    for h in hdrs:
                        items_qs = h.items.all()
                        # Agregações
                        agg = items_qs.aggregate(
                            total_qtd=Sum('quantidade'),
                            total_bruto=Sum('valor_produzido'),
                            total_imposto=Sum('imposto'),
                            total_liquido=Sum('valor_liquido'),
                        )
                        zero = Decimal('0.00')
                        total_bruto = agg['total_bruto'] or zero
                        total_imposto = agg['total_imposto'] or zero
                        total_liquido_informado = agg['total_liquido'] or zero
                        liquido_calculado = (total_bruto or zero) - (total_imposto or zero)
                        diferenca = total_liquido_informado - liquido_calculado
                        taxa_media_impostos = (total_imposto / total_bruto * Decimal('100')) if total_bruto and total_bruto != zero else None
                        percent_diferenca = (diferenca / liquido_calculado * Decimal('100')) if liquido_calculado and liquido_calculado != zero else None

                        # Analytics por procedimento/convênio e alertas (igual à página de detalhe)
                        profit_by_proc: dict[str, Decimal] = defaultdict(lambda: zero)
                        profit_by_conv: dict[str, Decimal] = defaultdict(lambda: zero)
                        tax_by_conv: dict[str, Decimal] = defaultdict(lambda: zero)
                        for it in items_qs:
                            vp = it.valor_produzido or zero
                            imp = it.imposto or zero
                            liq = it.valor_liquido if it.valor_liquido is not None else (vp - imp)
                            profit_by_proc[it.procedimento or '(sem procedimento)'] += (liq or zero)
                            conv = it.convenio or '(sem convênio)'
                            profit_by_conv[conv] += (liq or zero)
                            tax_by_conv[conv] += (imp or zero)
                        top_proc_name, top_proc_value = (None, zero)
                        if profit_by_proc:
                            top_proc_name, top_proc_value = max(profit_by_proc.items(), key=lambda kv: kv[1])
                        top_conv_name, top_conv_value = (None, zero)
                        if profit_by_conv:
                            top_conv_name, top_conv_value = max(profit_by_conv.items(), key=lambda kv: kv[1])

                        alerts = []
                        tolerance = Decimal('0.10')
                        for conv, lucro in profit_by_conv.items():
                            imp = tax_by_conv.get(conv, zero)
                            if imp == zero and lucro == zero:
                                continue
                            if lucro < imp:
                                alerts.append({
                                    'tipo': 'lucro_menor_que_imposto',
                                    'convenio': conv,
                                    'lucro': lucro,
                                    'imposto': imp,
                                    'diferenca': lucro - imp,
                                    'percent': ((lucro - imp) / imp * Decimal('100')) if imp != zero else None,
                                })
                            else:
                                diff = abs(lucro - imp)
                                if imp != zero and (diff <= (imp * tolerance)):
                                    signed_diff = lucro - imp
                                    alerts.append({
                                        'tipo': 'lucro_quase_igual_imposto',
                                        'convenio': conv,
                                        'lucro': lucro,
                                        'imposto': imp,
                                        'diferenca': signed_diff,
                                        'percent': (signed_diff / imp * Decimal('100')) if imp != zero else None,
                                    })

                        worst_conv_name, worst_conv_pct = None, None
                        worst_conv_lucro, worst_conv_imposto = zero, zero
                        percents = []
                        for conv, lucro in profit_by_conv.items():
                            imp = tax_by_conv.get(conv, zero)
                            if lucro == zero:
                                continue
                            pct = (imp / lucro * Decimal('100')) if lucro != zero else None
                            if pct is not None:
                                percents.append((conv, pct, lucro, imp))
                        if percents:
                            worst_conv_name, worst_conv_pct, worst_conv_lucro, worst_conv_imposto = max(percents, key=lambda x: x[1])

                        summary = {
                            'count': items_qs.count(),
                            'total_qtd': agg['total_qtd'] or zero,
                            'bruto': total_bruto,
                            'impostos': total_imposto,
                            'liquido_calculado': liquido_calculado,
                            'liquido_informado': total_liquido_informado,
                            'diferenca': diferenca,
                            'taxa_media_impostos': taxa_media_impostos,
                            'percent_diferenca': percent_diferenca,
                            'top_procedimento_nome': top_proc_name,
                            'top_procedimento_valor': top_proc_value,
                            'top_convenio_nome': top_conv_name,
                            'top_convenio_valor': top_conv_value,
                            'alerts': alerts,
                            'worst_convenio_nome': worst_conv_name,
                            'worst_convenio_percent': worst_conv_pct,
                            'worst_convenio_lucro': worst_conv_lucro,
                            'worst_convenio_imposto': worst_conv_imposto,
                        }
                        entries.append({'header': h, 'summary': summary, 'items': items_qs})

                    # Consolidado geral (todos os profissionais)
                    zero = Decimal('0.00')
                    total_count = 0
                    total_qtd = Decimal('0')
                    total_bruto_all = zero
                    total_imposto_all = zero
                    total_liquido_info_all = zero
                    from collections import defaultdict
                    profit_by_proc_all: dict[str, Decimal] = defaultdict(lambda: zero)
                    profit_by_conv_all: dict[str, Decimal] = defaultdict(lambda: zero)
                    tax_by_conv_all: dict[str, Decimal] = defaultdict(lambda: zero)
                    for e in entries:
                        for it in e['items']:
                            total_count += 1
                            total_qtd += (it.quantidade or Decimal('0'))
                            vp = it.valor_produzido or zero
                            imp = it.imposto or zero
                            total_bruto_all += vp
                            total_imposto_all += imp
                            liq_info = it.valor_liquido
                            if liq_info is not None:
                                total_liquido_info_all += liq_info
                            # para analytics
                            liq = liq_info if liq_info is not None else (vp - imp)
                            proc = it.procedimento or '(sem procedimento)'
                            conv = it.convenio or '(sem convênio)'
                            profit_by_proc_all[proc] += (liq or zero)
                            profit_by_conv_all[conv] += (liq or zero)
                            tax_by_conv_all[conv] += (imp or zero)

                    liquido_calc_all = total_bruto_all - total_imposto_all
                    diferenca_all = total_liquido_info_all - liquido_calc_all
                    taxa_media_imp_all = (total_imposto_all / total_bruto_all * Decimal('100')) if total_bruto_all and total_bruto_all != zero else None
                    percent_dif_all = (diferenca_all / liquido_calc_all * Decimal('100')) if liquido_calc_all and liquido_calc_all != zero else None

                    top_proc_name, top_proc_value = (None, zero)
                    if profit_by_proc_all:
                        top_proc_name, top_proc_value = max(profit_by_proc_all.items(), key=lambda kv: kv[1])
                    top_conv_name, top_conv_value = (None, zero)
                    if profit_by_conv_all:
                        top_conv_name, top_conv_value = max(profit_by_conv_all.items(), key=lambda kv: kv[1])

                    worst_conv_name, worst_conv_pct = None, None
                    worst_conv_lucro, worst_conv_imposto = zero, zero
                    percents = []
                    for conv, lucro in profit_by_conv_all.items():
                        imp = tax_by_conv_all.get(conv, zero)
                        if lucro == zero:
                            continue
                        pct = (imp / lucro * Decimal('100')) if lucro != zero else None
                        if pct is not None:
                            percents.append((conv, pct, lucro, imp))
                    if percents:
                        worst_conv_name, worst_conv_pct, worst_conv_lucro, worst_conv_imposto = max(percents, key=lambda x: x[1])

                    summary_all = {
                        'count': total_count,
                        'total_qtd': total_qtd,
                        'bruto': total_bruto_all,
                        'impostos': total_imposto_all,
                        'liquido_calculado': liquido_calc_all,
                        'liquido_informado': total_liquido_info_all,
                        'diferenca': diferenca_all,
                        'taxa_media_impostos': taxa_media_imp_all,
                        'percent_diferenca': percent_dif_all,
                        'top_procedimento_nome': top_proc_name,
                        'top_procedimento_valor': top_proc_value,
                        'top_convenio_nome': top_conv_name,
                        'top_convenio_valor': top_conv_value,
                        'worst_convenio_nome': worst_conv_name,
                        'worst_convenio_percent': worst_conv_pct,
                        'worst_convenio_lucro': worst_conv_lucro,
                        'worst_convenio_imposto': worst_conv_imposto,
                    }

                    return render(request, 'reconciliation/consolidated.html', {
                        'entries': entries,
                        'summary_all': summary_all,
                        'repasse_numero': hdrs[0].repasse_numero,
                        'terceiro_nome': hdrs[0].terceiro_nome,
                        'competencia': hdrs[0].competencia,
                        'cnpj': hdrs[0].cnpj,
                        'previsao_pagamento': hdrs[0].previsao_pagamento,
                        # IDs dos headers para o chat consolidado
                        'header_ids': [h.id for h in hdrs],
                    })
                hdr = hdrs[0]
            finally:
                if created_temp:
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
            return redirect(reverse('remittance_detail', args=[hdr.id]))
    else:
        form = RemittanceUploadForm()
    return render(request, 'reconciliation/upload.html', {'form': form})


@login_required
def remittance_detail(request, id: int):
    hdr = RemittanceHeader.objects.prefetch_related('items').get(id=id)
    agg = hdr.items.aggregate(
        total_qtd=Sum('quantidade'),
        total_bruto=Sum('valor_produzido'),
        total_imposto=Sum('imposto'),
        total_liquido=Sum('valor_liquido'),
    )
    zero = Decimal('0.00')
    total_bruto = agg['total_bruto'] or zero
    total_imposto = agg['total_imposto'] or zero
    total_liquido_informado = agg['total_liquido'] or zero
    liquido_calculado = (total_bruto or zero) - (total_imposto or zero)
    diferenca = total_liquido_informado - liquido_calculado
    taxa_media_impostos = (total_imposto / total_bruto * Decimal('100')) if total_bruto and total_bruto != zero else None
    percent_diferenca = (diferenca / liquido_calculado * Decimal('100')) if liquido_calculado and liquido_calculado != zero else None

    # --- Analytics: profitability by procedure and by convenio ---
    from collections import defaultdict
    items = list(hdr.items.all())
    profit_by_proc: dict[str, Decimal] = defaultdict(lambda: Decimal('0.00'))
    profit_by_conv: dict[str, Decimal] = defaultdict(lambda: Decimal('0.00'))
    tax_by_conv: dict[str, Decimal] = defaultdict(lambda: Decimal('0.00'))
    for it in items:
        vp = it.valor_produzido or zero
        imp = it.imposto or zero
        # Prefer informed líquido when present; otherwise compute
        liq = it.valor_liquido if it.valor_liquido is not None else (vp - imp)
        profit_by_proc[it.procedimento or '(sem procedimento)'] += (liq or zero)
        conv = it.convenio or '(sem convênio)'
        profit_by_conv[conv] += (liq or zero)
        tax_by_conv[conv] += (imp or zero)

    # Top profit by procedure and convenio
    top_proc_name, top_proc_value = None, zero
    if profit_by_proc:
        top_proc_name, top_proc_value = max(profit_by_proc.items(), key=lambda kv: kv[1])
    top_conv_name, top_conv_value = None, zero
    if profit_by_conv:
        top_conv_name, top_conv_value = max(profit_by_conv.items(), key=lambda kv: kv[1])

    # Alerts: convenios where profit < taxes or almost equal
    alerts = []
    tolerance = Decimal('0.10')  # 10% considered "quase igual"
    for conv, lucro in profit_by_conv.items():
        imp = tax_by_conv.get(conv, zero)
        if imp == zero and lucro == zero:
            continue
        if lucro < imp:
            alerts.append({
                'tipo': 'lucro_menor_que_imposto',
                'convenio': conv,
                'lucro': lucro,
                'imposto': imp,
                'diferenca': lucro - imp,
                'percent': ((lucro - imp) / imp * Decimal('100')) if imp != zero else None,
            })
        else:
            # quase igual: |lucro - imposto| <= 10% do imposto
            diff = abs(lucro - imp)
            if imp != zero and (diff <= (imp * tolerance)):
                # sinal da diferença importa para análise
                signed_diff = lucro - imp
                alerts.append({
                    'tipo': 'lucro_quase_igual_imposto',
                    'convenio': conv,
                    'lucro': lucro,
                    'imposto': imp,
                    'diferenca': signed_diff,
                    'percent': (signed_diff / imp * Decimal('100')) if imp != zero else None,
                })

    # Worst convenio by imposto/lucro percentage (higher is worse). Ignore lucro == 0 to avoid division by zero.
    worst_conv_name, worst_conv_pct = None, None
    worst_conv_lucro, worst_conv_imposto = zero, zero
    percents = []
    for conv, lucro in profit_by_conv.items():
        imp = tax_by_conv.get(conv, zero)
        if lucro == zero:
            continue
        pct = (imp / lucro * Decimal('100')) if lucro != zero else None
        if pct is not None:
            percents.append((conv, pct, lucro, imp))
    if percents:
        worst_conv_name, worst_conv_pct, worst_conv_lucro, worst_conv_imposto = max(percents, key=lambda x: x[1])

    summary = {
        'count': hdr.items.count(),
        'total_qtd': agg['total_qtd'] or zero,
        'bruto': total_bruto,
        'impostos': total_imposto,
        'liquido_calculado': liquido_calculado,
        'liquido_informado': total_liquido_informado,
        'diferenca': diferenca,
        'taxa_media_impostos': taxa_media_impostos,
        'percent_diferenca': percent_diferenca,
        # New analytics
        'top_procedimento_nome': top_proc_name,
        'top_procedimento_valor': top_proc_value,
        'top_convenio_nome': top_conv_name,
        'top_convenio_valor': top_conv_value,
        'alerts': alerts,
        'worst_convenio_nome': worst_conv_name,
        'worst_convenio_percent': worst_conv_pct,
        'worst_convenio_lucro': worst_conv_lucro,
        'worst_convenio_imposto': worst_conv_imposto,
    }
    return render(request, 'reconciliation/detail.html', {'header': hdr, 'summary': summary})


@login_required
def reprocess_remittance(request, id: int):
    hdr = RemittanceHeader.objects.get(id=id)
    if not hdr.original_file:
        messages.error(request, 'Arquivo original não disponível para reprocessamento.')
        return redirect(reverse('remittance_detail', args=[hdr.id]))
    try:
        header_parsed, items = parse_pdf(Path(hdr.original_file.path))
        with transaction.atomic():
            hdr.items.all().delete()
            from .models import RemittanceItem
            RemittanceItem.objects.bulk_create([
                RemittanceItem(
                    header=hdr,
                    atendimento=i.atendimento,
                    conta=i.conta,
                    paciente=i.paciente,
                    convenio=i.convenio,
                    categoria=i.categoria,
                    data=i.data,
                    codigo=i.codigo,
                    procedimento=i.procedimento,
                    funcao=i.funcao,
                    quantidade=i.quantidade,
                    valor_produzido=i.valor_produzido,
                    imposto=i.imposto,
                    valor_liquido=i.valor_liquido,
                ) for i in items
            ])
        messages.success(request, f'Reprocessamento concluído. Itens importados: {len(items)}')
    except Exception as e:
        messages.error(request, f'Falha ao reprocessar: {e}')
    return redirect(reverse('remittance_detail', args=[hdr.id]))


@login_required
def qa_remittance(request, id: int):
    """Answer user questions about a specific remittance using Gemini and the remittance data as context."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Método não permitido'}, status=405)

    question = request.POST.get('q', '').strip()
    if not question:
        return JsonResponse({'error': 'Pergunta vazia'}, status=400)

    hdr = RemittanceHeader.objects.prefetch_related('items').get(id=id)
    zero = Decimal('0.00')
    agg = hdr.items.aggregate(
        total_qtd=Sum('quantidade'),
        total_bruto=Sum('valor_produzido'),
        total_imposto=Sum('imposto'),
        total_liquido=Sum('valor_liquido'),
    )
    total_bruto = agg['total_bruto'] or zero
    total_imposto = agg['total_imposto'] or zero
    total_liquido_informado = agg['total_liquido'] or zero
    liquido_calculado = (total_bruto or zero) - (total_imposto or zero)

    # Intent: handle duplicates deterministically when asked (clientes/pacientes repetidos)
    ql = question.lower()
    if (('cliente' in ql or 'paciente' in ql) and (
        'mais de 1' in ql or 'mais de uma' in ql or 'repetid' in ql or 'duplicad' in ql)):
        from collections import Counter
        names = [ (it.paciente or '').strip() for it in hdr.items.all() if (it.paciente or '').strip() ]
        key_names = [ n.lower() for n in names ]
        counts = Counter(key_names)
        # map back to a display name (first occurrence's casing)
        display_map = {}
        for it in hdr.items.all():
            n = (it.paciente or '').strip()
            if not n: continue
            k = n.lower()
            if k not in display_map:
                display_map[k] = n
        repeated = [(display_map[k], c) for k, c in counts.items() if c > 1]
        repeated.sort(key=lambda x: (-x[1], x[0]))
        if not repeated:
            ai_text = "Nenhum cliente/paciente aparece mais de 1 vez nos registros."
        else:
            lines = ["Clientes/pacientes com mais de 1 ocorrência:", ""]
            for name, c in repeated:
                suf = 'ocorrência' if c == 1 else 'ocorrências'
                lines.append(f"- {name}: {c} {suf}")
            ai_text = "\n".join(lines)
        return JsonResponse({'answer': ai_text})

    # Small, structured context
    items = list(hdr.items.all())
    # Build CSV-like rows to keep compact
    def fmt(v):
        return '' if v is None else str(v)
    rows = [
        "|".join([
            it.atendimento or '',
            it.data or '',
            it.paciente or '',
            it.convenio or '',
            it.categoria or '',
            it.codigo or '',
            (it.procedimento or '')[:120],
            fmt(it.quantidade),
            fmt(it.valor_produzido),
            fmt(it.imposto),
            fmt(it.valor_liquido if it.valor_liquido is not None else ((it.valor_produzido or zero) - (it.imposto or zero)))
        ]) for it in items
    ]
    header_row = "Atendimento|Data|Paciente|Convênio|Categoria|Código|Procedimento|Qtd|Produzido|Imposto|Líquido"
    table_text = "\n".join([header_row] + rows[:800])  # safety cap

    sys_preamble = (
        "Você é uma assistente financeira. Responda em português, de forma objetiva e com números em padrão brasileiro (R$ e vírgula decimal). "
        "Use apenas os dados fornecidos no contexto. Ao fazer contas, explique em 1 linha quando útil. "
        "Formate em Markdown simples (títulos curtos e listas com '-'), evitando tabelas e blocos de código."
    )
    summary_text = (
        f"Resumo: Bruto={total_bruto}; Impostos={total_imposto}; Líquido_calculado={liquido_calculado}; "
        f"Líquido_informado={total_liquido_informado}; Itens={len(items)}."
    )
    prompt = (
        f"{sys_preamble}\n\n"
        f"Demonstrativo do repasse do profissional {hdr.profissional_nome} (Especialidade: {hdr.especialidade}, Competência: {hdr.competencia}).\n"
        f"{summary_text}\n\n"
        f"Tabela (campos separados por |):\n{table_text}\n\n"
        f"Pergunta: {question}\n\n"
        f"Responda considerando os dados acima. Se referir valores, formate como R$ 1.234,56."
    )

    ai_text = call_gemini_api(prompt) or "Não consegui responder agora. Tente reformular a pergunta."
    return JsonResponse({'answer': ai_text})


@login_required
def qa_consolidated(request):
    """Answer user questions about the consolidated page (multiple headers) using Gemini.

    Expects POST with:
      - q: user question
      - ids: comma-separated list of RemittanceHeader IDs to include
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Método não permitido'}, status=405)

    question = request.POST.get('q', '').strip()
    ids_csv = request.POST.get('ids', '').strip()
    if not question:
        return JsonResponse({'error': 'Pergunta vazia'}, status=400)
    if not ids_csv:
        return JsonResponse({'error': 'IDs ausentes'}, status=400)

    try:
        ids = [int(x) for x in ids_csv.split(',') if x.strip()]
    except ValueError:
        return JsonResponse({'error': 'IDs inválidos'}, status=400)
    if not ids:
        return JsonResponse({'error': 'IDs vazios'}, status=400)

    headers = list(RemittanceHeader.objects.filter(id__in=ids).prefetch_related('items').all())
    if not headers:
        return JsonResponse({'error': 'Nenhum demonstrativo encontrado'}, status=404)

    zero = Decimal('0.00')
    # Totais consolidados
    total_count = 0
    total_qtd = Decimal('0')
    total_bruto = zero
    total_imposto = zero
    total_liquido_info = zero

    # Quebra por profissional
    per_prof = []  # (nome, especialidade, itens, bruto, imposto, liquido_info)

    # Linhas detalhadas (capadas) – adiciona o profissional no início
    rows = []
    header_row = "Profissional|Especialidade|Atendimento|Data|Paciente|Convênio|Categoria|Código|Procedimento|Qtd|Produzido|Imposto|Líquido"

    for h in headers:
        agg = h.items.aggregate(
            total_qtd=Sum('quantidade'),
            total_bruto=Sum('valor_produzido'),
            total_imposto=Sum('imposto'),
            total_liquido=Sum('valor_liquido'),
        )
        b = agg['total_bruto'] or zero
        imp = agg['total_imposto'] or zero
        li = agg['total_liquido'] or zero
        per_prof.append((h.profissional_nome or '-', h.especialidade or '-', h.items.count(), b, imp, li))

        total_count += h.items.count()
        total_qtd += (agg['total_qtd'] or Decimal('0'))
        total_bruto += b
        total_imposto += imp
        total_liquido_info += li

        for it in h.items.all():
            def fmt(v):
                return '' if v is None else str(v)
            rows.append("|".join([
                h.profissional_nome or '-',
                h.especialidade or '-',
                it.atendimento or '',
                it.data or '',
                it.paciente or '',
                it.convenio or '',
                it.categoria or '',
                it.codigo or '',
                (it.procedimento or '')[:120],
                fmt(it.quantidade),
                fmt(it.valor_produzido),
                fmt(it.imposto),
                fmt(it.valor_liquido if it.valor_liquido is not None else ((it.valor_produzido or zero) - (it.imposto or zero)))
            ]))

    liquido_calc = total_bruto - total_imposto
    summary_text = (
        f"Consolidado de {len(headers)} profissionais. Itens={total_count}; "
        f"Qtd_total={total_qtd}; Bruto={total_bruto}; Impostos={total_imposto}; "
        f"Líquido_calculado={liquido_calc}; Líquido_informado={total_liquido_info}."
    )

    # Pequena tabela por profissional
    per_prof_lines = ["Por profissional (itens, bruto, imposto, líquido informado):", ""]
    for nome, esp, count, b, imp, li in per_prof:
        per_prof_lines.append(f"- {nome} ({esp}): itens={count}, bruto={b}, imposto={imp}, líquido={li}")
    per_prof_text = "\n".join(per_prof_lines)

    table_text = "\n".join([header_row] + rows[:1200])  # segurança

    sys_preamble = (
        "Você é uma assistente financeira. Responda em português, de forma objetiva e com números em padrão brasileiro (R$ e vírgula decimal). "
        "Use apenas os dados fornecidos no contexto (consolidado e por profissional). Ao fazer contas, explique em 1 linha quando útil. "
        "Formate em Markdown simples (títulos curtos e listas com '-'), evitando tabelas e blocos de código."
    )
    prompt = (
        f"{sys_preamble}\n\n"
        f"{summary_text}\n\n{per_prof_text}\n\n"
        f"Tabela (campos separados por |):\n{table_text}\n\n"
        f"Pergunta: {question}\n\n"
        f"Responda considerando TODOS os dados acima (consolidado e se necessário por profissional)."
    )

    ai_text = call_gemini_api(prompt) or "Não consegui responder agora. Tente reformular a pergunta."
    return JsonResponse({'answer': ai_text})


@login_required
def list_prices(request):
    """Listagem dos preços do catálogo com filtros e paginação."""
    qs = ProcedurePrice.objects.select_related('catalog').all().order_by('codigo', 'convenio', 'categoria', 'hospital_nome')

    # Filtros
    catalog_id = request.GET.get('catalog')
    convenio = (request.GET.get('convenio') or '').strip()
    hospital = (request.GET.get('hospital') or '').strip()
    categoria = (request.GET.get('categoria') or '').strip()
    codigo = (request.GET.get('codigo') or '').strip()

    if catalog_id:
        qs = qs.filter(catalog_id=catalog_id)
    else:
        # Default to latest catalog if none selected
        latest = PriceCatalog.objects.order_by('-id').first()
        if latest:
            catalog_id = str(latest.id)
            qs = qs.filter(catalog=latest)
    if convenio:
        qs = qs.filter(convenio__icontains=convenio)
    if hospital:
        # buscar por nome ou CNPJ
        qs = qs.filter(Q(hospital_nome__icontains=hospital) | Q(hospital_cnpj__icontains=''.join(ch for ch in hospital if ch.isdigit())))
    if categoria:
        qs = qs.filter(categoria__icontains=categoria)
    if codigo:
        # normalizar para dígitos, mas também permitir busca parcial
        digits = ''.join(ch for ch in codigo if ch.isdigit())
        if digits:
            qs = qs.filter(codigo__icontains=digits)
        else:
            qs = qs.filter(codigo_original__icontains=codigo)

    # Paginação
    page_number = request.GET.get('page') or 1
    paginator = Paginator(qs, 25)
    page_obj = paginator.get_page(page_number)

    context = {
        'page_obj': page_obj,
        'filters': {
            'convenio': convenio,
            'hospital': hospital,
            'categoria': categoria,
            'codigo': codigo,
        }
    }
    return render(request, 'reconciliation/prices_list.html', context)


@login_required
def price_create(request):
    if not request.user.is_superuser:
        messages.error(request, 'Permissão negada.')
        return redirect('prices_list')
    if request.method == 'POST':
        form = ProcedurePriceForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, 'Preço criado com sucesso.')
            return redirect('prices_list')
    else:
        form = ProcedurePriceForm()
    return render(request, 'reconciliation/price_form.html', {'form': form, 'title': 'Novo preço'})


@login_required
def price_update(request, id: int):
    if not request.user.is_superuser:
        messages.error(request, 'Permissão negada.')
        return redirect('prices_list')
    obj = ProcedurePrice.objects.get(id=id)
    if request.method == 'POST':
        form = ProcedurePriceForm(request.POST, instance=obj)
        if form.is_valid():
            form.save()
            messages.success(request, 'Preço atualizado com sucesso.')
            return redirect('prices_list')
    else:
        form = ProcedurePriceForm(instance=obj)
    return render(request, 'reconciliation/price_form.html', {'form': form, 'title': f'Editar preço #{obj.id}'})


@login_required
def price_delete(request, id: int):
    if not request.user.is_superuser:
        messages.error(request, 'Permissão negada.')
        return redirect('prices_list')
    obj = ProcedurePrice.objects.get(id=id)
    if request.method == 'POST':
        obj.delete()
        messages.success(request, 'Preço excluído com sucesso.')
        return redirect('prices_list')
    return render(request, 'reconciliation/price_confirm_delete.html', {'obj': obj})


@login_required
def advanced_search(request):
    """Pesquisa avançada com múltiplos filtros nos dados de remessa."""
    form = AdvancedSearchForm(request.GET or None)
    
    # Verificar se há filtros aplicados
    has_search = bool(request.GET and any(request.GET.values()))
    
    if not has_search:
        # Sem pesquisa - só mostrar o formulário
        context = {
            'form': form,
            'entries': [],
            'summary_all': None,
            'total_results': 0,
            'applied_filters': {},
            'has_search': False,
        }
        return render(request, 'reconciliation/advanced_search.html', context)
    
    # Inicializar queryset
    qs = RemittanceHeader.objects.all()
    
    # Aplicar filtros se o formulário for válido
    if form.is_valid():
        data = form.cleaned_data
        
        # Filtros do RemittanceHeader
        if data.get('profissional'):
            qs = qs.filter(profissional_nome__icontains=data['profissional'])
        if data.get('especialidade'):
            qs = qs.filter(especialidade__icontains=data['especialidade'])
        if data.get('competencia'):
            qs = qs.filter(competencia__icontains=data['competencia'])
        if data.get('terceiro'):
            qs = qs.filter(terceiro_nome__icontains=data['terceiro'])
        if data.get('cnpj'):
            qs = qs.filter(cnpj__icontains=data['cnpj'])
        if data.get('repasse_numero'):
            qs = qs.filter(repasse_numero__icontains=data['repasse_numero'])
        
        # Filtros que requerem join com RemittanceItem
        item_filters = Q()
        has_item_filters = False
        
        if data.get('convenio'):
            item_filters &= Q(items__convenio__icontains=data['convenio'])
            has_item_filters = True
        if data.get('categoria'):
            item_filters &= Q(items__categoria__icontains=data['categoria'])
            has_item_filters = True
        if data.get('procedimento'):
            item_filters &= Q(items__procedimento__icontains=data['procedimento'])
            has_item_filters = True
        
        if has_item_filters:
            qs = qs.filter(item_filters).distinct()
        
        # Filtros de data
        if data.get('data_inicio'):
            qs = qs.filter(items__data__gte=data['data_inicio']).distinct()
        if data.get('data_fim'):
            qs = qs.filter(items__data__lte=data['data_fim']).distinct()
        
        # Filtros de valor
        if data.get('valor_min'):
            qs = qs.filter(items__valor_produzido__gte=data['valor_min']).distinct()
        if data.get('valor_max'):
            qs = qs.filter(items__valor_produzido__lte=data['valor_max']).distinct()
    
    # Paginação
    page_number = request.GET.get('page', 1)
    paginator = Paginator(qs, 10)
    page_obj = paginator.get_page(page_number)
    
    # Processar headers da página atual para gerar resumos
    headers = list(page_obj.object_list.prefetch_related('items'))
    
    if not headers:
        context = {
            'form': form,
            'page_obj': page_obj,
            'entries': [],
            'summary_all': None,
            'total_results': 0,
            'applied_filters': {},
            'has_search': True,
        }
        return render(request, 'reconciliation/advanced_search.html', context)
    
    # Gerar resumos individuais e consolidado (similar ao consolidated_dashboard)
    entries = []
    zero = Decimal('0.00')
    
    # Totais consolidados
    total_items = 0
    total_quantidade = zero
    total_bruto = zero
    total_imposto = zero
    total_liquido = zero
    
    for h in headers:
        items = list(h.items.all())
        
        # Resumo individual
        qtd_items = len(items)
        qtd_total = sum((it.quantidade or Decimal('1')) for it in items)
        bruto_total = sum((it.valor_produzido or zero) for it in items)
        imposto_total = sum((it.imposto or zero) for it in items)
        liquido_total = sum((it.valor_liquido or zero) for it in items)
        
        # Acumular totais
        total_items += qtd_items
        total_quantidade += qtd_total
        total_bruto += bruto_total
        total_imposto += imposto_total
        total_liquido += liquido_total
        
        entries.append({
            'header': h,
            'items': items,
            'qtd_items': qtd_items,
            'qtd_total': qtd_total,
            'bruto_total': bruto_total,
            'imposto_total': imposto_total,
            'liquido_total': liquido_total,
        })
    
    # Resumo consolidado
    diferenca = total_bruto - total_liquido
    taxa_media = (total_imposto / total_bruto * 100) if total_bruto > 0 else zero
    
    # Análise de procedimentos e convênios mais rentáveis
    all_items = []
    for entry in entries:
        all_items.extend(entry['items'])
    
    # Procedimento mais rentável
    procedimento_stats = {}
    for item in all_items:
        proc = item.procedimento or 'Não informado'
        if proc not in procedimento_stats:
            procedimento_stats[proc] = {'valor': zero, 'count': 0}
        procedimento_stats[proc]['valor'] += (item.valor_produzido or zero)
        procedimento_stats[proc]['count'] += 1
    
    procedimento_mais_rentavel = None
    if procedimento_stats:
        proc_max = max(procedimento_stats.items(), key=lambda x: x[1]['valor'])
        procedimento_mais_rentavel = {
            'nome': proc_max[0],
            'valor': proc_max[1]['valor']
        }
    
    # Convênio mais rentável
    convenio_stats = {}
    for item in all_items:
        conv = item.convenio or 'Não informado'
        if conv not in convenio_stats:
            convenio_stats[conv] = {'valor': zero, 'count': 0}
        convenio_stats[conv]['valor'] += (item.valor_produzido or zero)
        convenio_stats[conv]['count'] += 1
    
    convenio_mais_rentavel = None
    if convenio_stats:
        conv_max = max(convenio_stats.items(), key=lambda x: x[1]['valor'])
        convenio_mais_rentavel = {
            'nome': conv_max[0],
            'valor': conv_max[1]['valor']
        }
    
    # Pior convênio (maior taxa de imposto sobre lucro)
    convenio_imposto_stats = {}
    for item in all_items:
        conv = item.convenio or 'Não informado'
        valor_prod = item.valor_produzido or zero
        imposto = item.imposto or zero
        
        if conv not in convenio_imposto_stats:
            convenio_imposto_stats[conv] = {'valor_total': zero, 'imposto_total': zero}
        convenio_imposto_stats[conv]['valor_total'] += valor_prod
        convenio_imposto_stats[conv]['imposto_total'] += imposto
    
    pior_convenio = None
    if convenio_imposto_stats:
        # Calcular taxa de imposto para cada convênio
        convenio_taxas = []
        for conv, stats in convenio_imposto_stats.items():
            if stats['valor_total'] > 0:
                taxa = (stats['imposto_total'] / stats['valor_total'] * 100)
                convenio_taxas.append((conv, taxa))
        
        if convenio_taxas:
            conv_pior = max(convenio_taxas, key=lambda x: x[1])
            pior_convenio = {
                'nome': conv_pior[0],
                'taxa': conv_pior[1]
            }

    summary_all = {
        'qtd_items': total_items,
        'qtd_total': total_quantidade,
        'bruto_total': total_bruto,
        'imposto_total': total_imposto,
        'liquido_total': total_liquido,
        'diferenca': diferenca,
        'taxa_media': taxa_media,
        'procedimento_mais_rentavel': procedimento_mais_rentavel,
        'convenio_mais_rentavel': convenio_mais_rentavel,
        'pior_convenio': pior_convenio,
    }
    
    # Filtros aplicados para exibição
    applied_filters = {}
    if form.is_valid():
        for field, value in form.cleaned_data.items():
            if value:
                applied_filters[field] = value
    
    context = {
        'form': form,
        'page_obj': page_obj,
        'entries': entries,
        'summary_all': summary_all,
        'total_results': paginator.count,
        'applied_filters': applied_filters,
        'header_ids': [h.id for h in headers],
        'has_search': True,
        # Compatibilidade com template consolidated
        'repasse_numero': headers[0].repasse_numero if headers else '',
        'terceiro_nome': headers[0].terceiro_nome if headers else '',
        'competencia': headers[0].competencia if headers else '',
        'cnpj': headers[0].cnpj if headers else '',
        'previsao_pagamento': headers[0].previsao_pagamento if headers else '',
    }
    
    return render(request, 'reconciliation/advanced_search.html', context)
