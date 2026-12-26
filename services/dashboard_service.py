# services/dashboard_service.py
"""
Сервис для создания дашборда админа
Собирает и обрабатывает данные для отображения статистики
"""

import logging
from datetime import date, timedelta
from typing import Dict, List, Any
from sqlalchemy import func, and_

from database import SessionLocal
from models import NotificationDelivery, User, Tournament, Registration, RegistrationStatus, JudgePayment, RegistrationCancellation
from utils.registration_cancellation import (
    season_cancellation_filter,
    approved_cancellation_filter,
    count_season_approved_assignments,
    get_responsibility_label,
)
from utils.season import get_current_season_key, get_season_date_range
from utils.date_utils import get_today

logger = logging.getLogger(__name__)

class DashboardService:
    """Сервис для создания дашборда админа"""
    
    def __init__(self):
        self.session = SessionLocal()
    
    def __del__(self):
        if hasattr(self, 'session'):
            self.session.close()
    
    async def get_dashboard_data(self) -> Dict[str, Any]:
        """Получает все данные для дашборда"""
        try:
            missing = self.session.query(RegistrationCancellation).outerjoin(Tournament).filter(
                Tournament.tournament_id.is_(None)
            ).count()
            deliveries = dict(self.session.query(NotificationDelivery.status, func.count()).group_by(
                NotificationDelivery.status
            ).all())
            dashboard_data = {
                "missing_tournaments": missing,
                "deliveries": deliveries,
                'judges': await self._get_judges_stats(),
                'tournaments': await self._get_tournaments_stats(),
                'registrations': await self._get_registrations_stats(),
                'finances': await self._get_finances_stats(),
                'activity': await self._get_activity_stats(),
                'top_judges': await self._get_top_judges(),
                'season_info': await self._get_season_info(),
                'refusals': await self._get_refusals_stats(),
                'alerts': await self._get_alerts()
            }
            return dashboard_data
        except Exception as e:
            logger.error(f"Ошибка при получении данных дашборда: {e}")
            return {}
        finally:
            self.session.close()
    
    async def _get_judges_stats(self) -> Dict[str, Any]:
        """Статистика по судьям"""
        try:
            total_judges = self.session.query(User).count()
            
            # Активные судьи (с записями в текущем сезоне)
            current_season_start = self._get_current_season_start()
            active_judges = self.session.query(User).join(Registration).join(Tournament).filter(
                Tournament.date.between(current_season_start, self._get_current_season_end())
            ).distinct().count()
            
            # Модель не хранит дату создания профиля.
            new_judges_this_month = "нет даты регистрации"

            # Судьи с наибольшим количеством турниров
            most_active_judge = self.session.query(
                User.first_name,
                User.last_name,
                func.count(Registration.registration_id).label('tournaments_count')
            ).join(Registration).join(Tournament).filter(
                Tournament.date.between(current_season_start, self._get_current_season_end()),
                Registration.status == RegistrationStatus.APPROVED
            ).group_by(User.user_id).order_by(
                func.count(Registration.registration_id).desc()
            ).first()
            
            return {
                'total': total_judges,
                'active': active_judges,
                'new_this_month': new_judges_this_month,
                'most_active': {
                    'name': f"{most_active_judge[0]} {most_active_judge[1]}" if most_active_judge else "Нет данных",
                    'tournaments': most_active_judge[2] if most_active_judge else 0
                }
            }
        except Exception as e:
            logger.error(f"Ошибка при получении статистики судей: {e}")
            self.session.rollback()
            return {'total': 'недоступно', 'active': 'недоступно', 'new_this_month': 'недоступно', 'most_active': {'name': 'Нет данных'}}
    
    async def _get_tournaments_stats(self) -> Dict[str, Any]:
        """Статистика по турнирам"""
        try:
            current_season_start = self._get_current_season_start()
            
            # Все турниры в сезоне
            total_tournaments = self.session.query(Tournament).filter(
                Tournament.date.between(current_season_start, self._get_current_season_end())
            ).count()
            
            # Прошедшие турниры
            past_tournaments = self.session.query(Tournament).filter(
                and_(
                    Tournament.date.between(current_season_start, self._get_current_season_end()),
                    Tournament.date < get_today()
                )
            ).count()
            
            # Запланированные турниры
            planned_tournaments = self.session.query(Tournament).filter(
                Tournament.date.between(get_today(), self._get_current_season_end())
            ).count()
            
            # Ближайший турнир
            next_tournament = self.session.query(Tournament).filter(
                Tournament.date.between(get_today(), self._get_current_season_end())
            ).order_by(Tournament.date).first()
            
            # Популярный день недели
            popular_day = self.session.query(
                func.strftime('%w', Tournament.date).label('weekday'),
                func.count(Tournament.tournament_id).label('count')
            ).filter(
                Tournament.date.between(current_season_start, self._get_current_season_end())
            ).group_by('weekday').order_by(
                func.count(Tournament.tournament_id).desc()
            ).first()
            
            weekday_names = ['Воскресенье', 'Понедельник', 'Вторник', 'Среда', 'Четверг', 'Пятница', 'Суббота']
            popular_day_name = weekday_names[int(popular_day[0])] if popular_day else "Нет данных"
            
            return {
                'total_season': total_tournaments,
                'past': past_tournaments,
                'planned': planned_tournaments,
                'next': {
                    'name': next_tournament.name if next_tournament else "Нет запланированных",
                    'date': next_tournament.date.strftime('%d.%m.%Y') if next_tournament else "—",
                    'days_left': (next_tournament.date - get_today()).days if next_tournament else 0
                },
                'popular_day': popular_day_name
            }
        except Exception as e:
            logger.error(f"Ошибка при получении статистики турниров: {e}")
            self.session.rollback()
            return {'total_season': 'недоступно', 'past': 'недоступно', 'planned': 'недоступно',
                    'next': {'name': 'недоступно', 'date': '—', 'days_left': 0}, 'popular_day': 'недоступно'}
    
    async def _get_registrations_stats(self) -> Dict[str, Any]:
        """Статистика по заявкам"""
        try:
            # Ожидают рассмотрения
            pending = self.session.query(Registration).filter(
                Registration.status == RegistrationStatus.PENDING
            ).count()
            
            # В этой схеме нет времени подачи или принятия решения.
            return {"pending": pending}
        except Exception:
            logger.exception("Ошибка при получении статистики заявок")
            self.session.rollback()
            return {"pending": "недоступно"}

    async def _get_finances_stats(self) -> Dict[str, Any]:
        """Статистика по финансам"""
        try:
            # Выплачено судьям
            total_paid = self.session.query(func.sum(JudgePayment.amount)).filter(
                JudgePayment.is_paid == True,
                JudgePayment.amount.isnot(None)
            ).scalar() or 0
            
            # К доплате (неоплаченные)
            unpaid_amount = self.session.query(func.sum(JudgePayment.amount)).filter(
                JudgePayment.is_paid == False,
                JudgePayment.amount.isnot(None)
            ).scalar() or 0
            
            # Средний заработок за турнир
            avg_earnings = self.session.query(func.avg(JudgePayment.amount)).filter(
                JudgePayment.is_paid == True,
                JudgePayment.amount.isnot(None)
            ).scalar() or 0
            
            # Выплаты за месяц
            month_start = get_today().replace(day=1)
            monthly_payments = self.session.query(func.sum(JudgePayment.amount)).filter(
                and_(
                    JudgePayment.is_paid == True,
                    JudgePayment.payment_date >= month_start,
                    JudgePayment.amount.isnot(None)
                )
            ).scalar() or 0
            
            return {
                'total_paid': float(total_paid),
                'unpaid': float(unpaid_amount),
                'avg_per_tournament': float(avg_earnings),
                'monthly_payments': float(monthly_payments)
            }
        except Exception as e:
            logger.error(f"Ошибка при получении финансовой статистики: {e}")
            self.session.rollback()
            return {}
    
    async def _get_activity_stats(self) -> Dict[str, Any]:
        """Статистика активности"""
        try:
            # Записи за неделю
            week_ago = get_today() - timedelta(days=6)
            registrations_week = self.session.query(Registration).join(Tournament).filter(
                Tournament.date.between(week_ago, get_today())
            ).count()
            
            # Записи за месяц
            month_start = get_today().replace(day=1)
            registrations_month = self.session.query(Registration).join(Tournament).filter(
                Tournament.date.between(month_start, get_today())
            ).count()
            
            # Самый активный день недели
            popular_day = self.session.query(
                func.strftime('%w', Tournament.date).label('weekday'),
                func.count(Registration.registration_id).label('count')
            ).join(Registration).filter(
                Tournament.date.between(month_start, get_today())
            ).group_by('weekday').order_by(
                func.count(Registration.registration_id).desc()
            ).first()
            
            weekday_names = ['Воскресенье', 'Понедельник', 'Вторник', 'Среда', 'Четверг', 'Пятница', 'Суббота']
            popular_day_name = weekday_names[int(popular_day[0])] if popular_day else "Нет данных"
            
            return {
                'registrations_week': registrations_week,
                'registrations_month': registrations_month,
                'popular_day': popular_day_name
            }
        except Exception as e:
            logger.error(f"Ошибка при получении статистики активности: {e}")
            return {"registrations_week": "недоступно", "registrations_month": "недоступно", "popular_day": "Ошибка"}
    
    async def _get_top_judges(self) -> List[Dict[str, Any]]:
        """Топ судей по заработку"""
        try:
            top_judges = self.session.query(
                User.first_name,
                User.last_name,
                func.sum(JudgePayment.amount).label('total_amount'),
                func.count(JudgePayment.payment_id).label('tournaments_count')
            ).join(JudgePayment).filter(
                JudgePayment.is_paid == True,
                JudgePayment.amount.isnot(None)
            ).group_by(User.user_id).order_by(
                func.sum(JudgePayment.amount).desc()
            ).limit(5).all()
            
            return [
                {
                    'name': f"{judge[0]} {judge[1]}",
                    'amount': float(judge[2]),
                    'tournaments': judge[3],
                    'avg_per_tournament': float(judge[2]) / judge[3] if judge[3] > 0 else 0
                }
                for judge in top_judges
            ]
        except Exception as e:
            logger.error(f"Ошибка при получении топ судей: {e}")
            return []
    
    async def _get_season_info(self) -> Dict[str, Any]:
        """Информация о сезоне"""
        try:
            current_season_start = self._get_current_season_start()
            current_season_end = self._get_current_season_end()
            
            # Дней до конца сезона
            days_to_end = (current_season_end - get_today()).days
            
            # Прогресс сезона
            total_days = (current_season_end - current_season_start).days
            passed_days = (get_today() - current_season_start).days
            progress = min(100, max(0, (passed_days / total_days) * 100)) if total_days > 0 else 0
            
            return {
                'start': current_season_start.strftime('%d.%m.%Y'),
                'end': current_season_end.strftime('%d.%m.%Y'),
                'days_to_end': days_to_end,
                'progress': round(progress, 1)
            }
        except Exception as e:
            logger.error(f"Ошибка при получении информации о сезоне: {e}")
            return {'start': '—', 'end': '—', 'days_to_end': 0, 'progress': 0}
    
    async def _get_alerts(self) -> List[Dict[str, str]]:
        """Предупреждения и уведомления"""
        alerts = []
        
        try:
            # Неоплаченные турниры
            unpaid_count = self.session.query(JudgePayment).filter(
                JudgePayment.is_paid == False
            ).count()
            
            if unpaid_count > 0:
                alerts.append({
                    'type': 'warning',
                    'message': f'⚠️ {unpaid_count} неоплаченных турниров',
                    'action': 'admin_judge_earnings'
                })
            
            # Необработанные заявки
            pending_count = self.session.query(Registration).filter(
                Registration.status == RegistrationStatus.PENDING
            ).count()
            
            if pending_count > 0:
                alerts.append({
                    'type': 'info',
                    'message': f'📝 {pending_count} заявок ожидают рассмотрения',
                    'action': 'admin_review_registrations'
                })
            
            # Ближайшие турниры (завтра)
            tomorrow = get_today() + timedelta(days=1)
            tomorrow_tournaments = self.session.query(Tournament).filter(
                Tournament.date == tomorrow
            ).count()
            
            if tomorrow_tournaments > 0:
                alerts.append({
                    'type': 'info',
                    'message': f'🏆 Завтра {tomorrow_tournaments} турнир(ов)',
                    'action': 'admin_view_tournaments'
                })
            
        except Exception as e:
            logger.error(f"Ошибка при получении предупреждений: {e}")
        
        return alerts
    
    def _get_current_season_start(self) -> date:
        """Получает дату начала текущего сезона"""
        start, _ = get_season_date_range(get_current_season_key())
        return start
    
    def _get_current_season_end(self) -> date:
        """Получает дату окончания текущего сезона"""
        _, end = get_season_date_range(get_current_season_key())
        return end
    
    async def _get_refusals_stats(self) -> Dict[str, Any]:
        """Статистика по отказам судей после одобрения заявки."""
        try:
            season_start = self._get_current_season_start()
            season_end = self._get_current_season_end()
            season_end_exclusive = season_end + timedelta(days=1)
            season_filter = season_cancellation_filter(season_start, season_end_exclusive)
            approved_filter = and_(season_filter, approved_cancellation_filter())

            season_refusals = (
                self.session.query(func.count(RegistrationCancellation.cancellation_id))
                .filter(approved_filter)
                .scalar()
                or 0
            )
            season_approved_assignments = count_season_approved_assignments(
                self.session, season_start, season_end, season_filter
            )
            season_refusal_pct = (
                round((season_refusals / season_approved_assignments) * 100, 1)
                if season_approved_assignments > 0
                else 0.0
            )
            responsibility_label = get_responsibility_label(season_refusal_pct)

            month_rows = self.session.query(
                func.strftime('%Y-%m', RegistrationCancellation.cancelled_at).label('month_key'),
                func.count(RegistrationCancellation.cancellation_id).label('cnt')
            ).filter(approved_filter).group_by('month_key').all()

            month_names = ['Январь', 'Февраль', 'Март', 'Апрель', 'Май', 'Июнь', 'Июль', 'Август', 'Сентябрь', 'Октябрь', 'Ноябрь', 'Декабрь']
            monthly = []
            for month_key, cnt in sorted(month_rows, key=lambda row: row[0]):
                if cnt <= 0:
                    continue
                year, month = month_key.split('-')
                monthly.append({
                    'month_key': month_key,
                    'month': f"{month_names[int(month) - 1]} {year}",
                    'refusals': cnt,
                })

            return {
                'season_refusals': season_refusals,
                'season_approved_assignments': season_approved_assignments,
                'season_refusal_pct': season_refusal_pct,
                'responsibility_label': responsibility_label,
                'responsibility_score': max(0, round(100 - season_refusal_pct, 1)),
                'monthly': monthly
            }
        except Exception as e:
            logger.error(f"Ошибка при получении статистики отказов: {e}")
            return {
                'season_refusals': 0,
                'season_approved_assignments': 0,
                'season_refusal_pct': 0.0,
                'responsibility_label': 'Нет данных',
                'responsibility_score': 100.0,
                'monthly': []
            }

def get_dashboard_service() -> DashboardService:
    return DashboardService()
